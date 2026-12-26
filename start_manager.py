# coding: utf-8
"""CapsWriter 本地输入管理器：唯一 UI、唯一任务栏入口、唯一生命周期入口。"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import queue
import signal
import socket
import subprocess
import sys
import time
import tkinter as tk
import tkinter.simpledialog as simpledialog
import sounddevice as sd
from pathlib import Path
from tkinter import messagebox, ttk
from typing import Any

from config_server import ServerConfig
from core.client.audio.devices import is_remote_input, preferred_input_device
from core.runtime_settings import ROOT_DIR, load_settings, save_settings
from core.runtime_self_test import run_frozen_runtime_self_test
from core.software_update import (
    INSTALLER_ASSET,
    UpdateCheckError,
    check_for_update,
    is_installed,
    load_release_info,
)
from core.startup import is_startup_enabled, set_startup_enabled
from cw_ui import (
    RADIUS_CARD,
    RADIUS_CONTROL,
    RADIUS_FIELD,
    RADIUS_STATUS,
    RoundedButton,
    RoundedEntry,
    RoundedLabel,
    RoundedPanel,
)


INSTANCE_FILE = ROOT_DIR / "logs" / "manager-instance.json"
HOT_FILE = ROOT_DIR / "hot.txt"
RULE_FILE = ROOT_DIR / "hot-rule.txt"
SERVER_HOT_FILE = ROOT_DIR / "hot-server.txt"
MUTEX_NAME = "Local\\CapsWriterOfflineManager"
BRAND_ICON_SIZE = 26


def _hex_luminance(color: str) -> float:
    """计算十六进制颜色的相对亮度，用于选择清晰的前景色。"""
    value = str(color).strip().lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    if len(value) != 6:
        raise ValueError(f"unsupported color: {color}")
    channels = [int(value[index:index + 2], 16) / 255.0 for index in (0, 2, 4)]
    linear = [
        channel / 12.92 if channel <= 0.03928 else ((channel + 0.055) / 1.055) ** 2.4
        for channel in channels
    ]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def readable_foreground(background: str, colors: dict[str, str]) -> str:
    """在深色正文色与白色之间选择在背景上对比更高的一种。"""
    white = colors.get("white", "#FFFFFF")
    dark = colors.get("text", "#292638")
    try:
        bg_lum = _hex_luminance(background)
        dark_lum = _hex_luminance(dark)
        white_lum = _hex_luminance(white)
    except (TypeError, ValueError):
        return white
    dark_ratio = (max(bg_lum, dark_lum) + 0.05) / (min(bg_lum, dark_lum) + 0.05)
    white_ratio = (max(bg_lum, white_lum) + 0.05) / (min(bg_lum, white_lum) + 0.05)
    return dark if dark_ratio >= white_ratio else white


def runtime_command(script_name: str) -> list[str]:
    """源码走 Python；完整发行包中的管理器改为直接启动冻结后的 exe。"""
    if getattr(sys, "frozen", False):
        executable = ROOT_DIR / f"{Path(script_name).stem}.exe"
        if executable.is_file():
            return [str(executable)]
    return [sys.executable, script_name]


class InstanceGuard:
    def __init__(self) -> None:
        self.handle = None

    def acquire(self) -> bool:
        self.handle = ctypes.windll.kernel32.CreateMutexW(None, False, MUTEX_NAME)
        return ctypes.windll.kernel32.GetLastError() != 183

    def release(self) -> None:
        if self.handle:
            ctypes.windll.kernel32.CloseHandle(self.handle)
            self.handle = None


def stop_previous_manager() -> None:
    """校验旧实例 PID 身份后终止旧管理器，不按过期 PID 猜测目标。"""
    from core.process_lifecycle import (
        find_capswriter_process,
        process_create_time,
        read_instance_record,
        remove_instance_record_if_owned,
        terminate_verified_process_tree,
        wait_for_process_exit,
    )
    record = read_instance_record(INSTANCE_FILE)
    if record is None:
        return
    pid, expected_create_time = record
    if pid == os.getpid():
        return
    process = find_capswriter_process(
        pid, ROOT_DIR, "manager", expected_create_time,
    )
    if process is None:
        return
    create_time = process_create_time(process)
    if not terminate_verified_process_tree(process):
        return
    if wait_for_process_exit(
        pid, create_time if create_time is not None else expected_create_time,
        timeout_ms=5000,
    ):
        remove_instance_record_if_owned(INSTANCE_FILE, pid, expected_create_time)


def stop_managed_process_tree(process: subprocess.Popen, timeout: float = 4) -> None:
    """立即结束管理器创建的进程树，不阻塞等待或按 PID 外调 taskkill。"""
    from core.process_lifecycle import stop_managed_process_tree as _stop_tree
    _stop_tree(process)


def local_server_is_available(timeout: float = 0.3) -> bool:
    """返回本机 6016 端口是否已有可连接的 CapsWriter 服务端。"""
    try:
        with socket.create_connection(("127.0.0.1", int(ServerConfig.port)), timeout=timeout):
            return True
    except OSError:
        return False


def force_stop_local_capswriter_server(wait_ms: int = 3000) -> tuple[bool, str]:
    """只在 6016 的监听者明确属于当前源码目录时，立即结束该服务端进程树。"""
    from core.process_lifecycle import (
        inspect_listening_service,
        process_create_time,
        terminate_verified_process_tree,
        wait_for_process_exit,
    )
    kind, process, message = inspect_listening_service(
        int(ServerConfig.port), ROOT_DIR, "server",
    )
    if kind == "none":
        return True, "没有遗留服务端"
    if kind in {"foreign", "unknown"}:
        if "已拒绝" not in message:
            message = f"{message}，已拒绝结束"
        return False, message
    if process is None:
        return False, "无法确认 6016 监听进程的归属，已拒绝结束"
    create_time = process_create_time(process)
    try:
        pid = int(process.pid)
    except Exception:
        pid = None
    if not terminate_verified_process_tree(process):
        return False, "无法结束遗留 CapsWriter 服务端，已拒绝结束"
    if wait_ms > 0 and pid is not None:
        if not wait_for_process_exit(pid, create_time, timeout_ms=wait_ms):
            return False, "已请求结束遗留 CapsWriter 服务端，但进程尚未退出"
    return True, "已强制结束遗留 CapsWriter 服务端"


def read_lines(path: Path) -> list[str]:
    try:
        return [line.strip() for line in path.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith("#")]
    except OSError:
        return []


def write_lines(path: Path, values: list[str], header: str) -> None:
    cleaned = list(dict.fromkeys(value.strip() for value in values if value.strip()))
    path.write_text(header + "\n" + "\n".join(cleaned) + ("\n" if cleaned else ""), encoding="utf-8")


def build_client_hotword_entry(target: str, aliases: str = "") -> str:
    """把最终输出和模型错识别写法合成 hot.txt 的一条定向纠错规则。"""
    parts = [target.strip(), *(part.strip() for part in aliases.split("|"))]
    unique_parts = list(dict.fromkeys(part for part in parts if part))
    return " | ".join(unique_parts)


def server_hotword_supported(model_type: str) -> bool:
    """返回当前服务端识别引擎是否会读取 hot-server.txt。"""
    return model_type.strip().lower() not in {"qwen_asr", "paraformer"}


def server_hotword_page_visible(model_type: str) -> bool:
    """Qwen 引擎不显示服务端热词入口，让界面保持单入口。"""
    return not model_type.strip().lower().startswith("qwen")


def server_hotword_help(model_type: str, count: int) -> str:
    """说明当前识别引擎是否真的会读取服务端热词。"""
    if not server_hotword_supported(model_type):
        return (
            f"服务端识别热词库（hot-server.txt，{count} 条）。"
            f"当前引擎 {model_type} 不读取服务端热词；这里的改动不会影响识别结果。"
            "请使用客户端定向纠错。"
        )
    return (
        f"服务端识别热词库（hot-server.txt，{count} 条）。"
        "保存后会自动重启识别引擎，使模型重新载入热词。"
    )


def read_rule_rows(path: Path) -> tuple[list[str], list[tuple[str, str]]]:
    """读取转换规则，保留注释/无法在表格中表达的行，规则拆成原词和替换词。"""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return [], []
    preserved: list[str] = []
    rows: list[tuple[str, str]] = []
    for line in lines:
        if " = " not in line or line.lstrip().startswith("#"):
            preserved.append(line)
            continue
        source, replacement = line.split(" = ", maxsplit=1)
        source, replacement = source.strip(), replacement.strip()
        if source:
            rows.append((source, replacement))
        else:
            preserved.append(line)
    return preserved, rows


def write_rule_rows(path: Path, preserved: list[str], rows: list[tuple[str, str]]) -> None:
    """写回二维规则表，同时保留原有说明注释。"""
    unique_rows = list(dict.fromkeys((source.strip(), replacement.strip()) for source, replacement in rows if source.strip()))
    content = [*preserved, *(f"{source} = {replacement}" for source, replacement in unique_rows)]
    path.write_text(("\n".join(content) + "\n") if content else "", encoding="utf-8")


def log_line_tag(line: str) -> str | None:
    """为日志行返回显示标签；按最高严重级别着色。"""
    upper = line.upper()
    if "CRITICAL" in upper or "ERROR" in upper or "TRACEBACK" in upper:
        return "log_error"
    if "WARNING" in upper or " WARN" in upper:
        return "log_warning"
    if "DEBUG" in upper:
        return "log_debug"
    if "INFO" in upper:
        return "log_info"
    if line.lstrip().startswith("====="):
        return "log_section"
    return None


def reconnect_log_excerpt(client_log: str, max_lines: int = 40) -> str:
    """提取客户端麦克风重连事件，固定放在运行日志底部便于观测。"""
    lines = [line for line in client_log.splitlines() if "[麦克风重连]" in line]
    if not lines:
        return "暂无麦克风重连事件"
    return "\n".join(lines[-max_lines:])


def microphone_status_text(device: dict[str, Any]) -> str:
    """生成顶部状态栏的默认输入设备说明。"""
    return f"麦克风：已连接 · #{device['index']} {device.get('name', '未知设备')}"


_INPUT_NOTICE_COOLDOWN_SECONDS = 30.0
_INPUT_NOTICE_UNSET = object()
# 只认客户端日志中 recorder.py 输出、且消息体以标记开头的新行，
# 避免用户语音文本或其它模块日志里出现同名字符串时误触发。
_INPUT_MARKER_LINE_RE = re.compile(
    r"^(?:\d{1,2}:\d{2}(?::\d{2})?(?:\.\d{1,6})?\s+)?"
    r"(?:WARNING|INFO)\s+"
    r"\[\s*(?:[^\]\s]*[\\/])?recorder\.py:\s*\d+\s*\]\s+"
    r"(?P<kind>CW_INPUT_(?:SILENT|SIGNAL))(?:\s|$)"
)


def input_log_markers(client_log: str) -> list[tuple[str, str]]:
    """提取客户端日志里的输入静音/正常标记，返回 (原始行, 类型)。"""
    markers: list[tuple[str, str]] = []
    for raw_line in client_log.splitlines():
        line = raw_line.strip()
        match = _INPUT_MARKER_LINE_RE.match(line)
        if not match:
            continue
        kind = "silent" if match.group("kind") == "CW_INPUT_SILENT" else "signal"
        markers.append((line, kind))
    return markers


def input_device_identity(device: dict[str, Any] | None) -> Any:
    """生成判断设备切换的稳定标识；断开时返回 None。"""
    if not isinstance(device, dict) or not device:
        return None
    endpoint_id = device.get("endpoint_id")
    if endpoint_id:
        return ("endpoint", str(endpoint_id))
    return ("device", device.get("index"), str(device.get("name", "")))


def input_silent_notice_text(device: dict[str, Any] | None) -> str:
    """静音时复用顶部设备状态显示的简短醒目提示。"""
    if isinstance(device, dict) and is_remote_input(device):
        return "未收到声音：请检查手边电脑的麦克风电源或静音"
    return "未收到声音：请检查麦克风电源或静音"


class CapsWriterManager(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        from core.app_icon import apply_tk_icon, set_windows_taskbar_icon
        apply_tk_icon(self)
        def _set_taskbar_icon_on_first_map(event: tk.Event) -> None:
            if event.widget is self:
                self.unbind("<Map>", map_binding_id)
                self.after_idle(lambda: set_windows_taskbar_icon(self))

        map_binding_id = self.bind("<Map>", _set_taskbar_icon_on_first_map, add="+")
        self.title("CapsWriter 本地输入管理器")
        self.geometry("860x560")
        self.minsize(860, 560)
        self._configure_vscode_theme()
        self.children_processes: list[subprocess.Popen] = []
        self._server_process: subprocess.Popen | None = None
        self._client_process: subprocess.Popen | None = None
        self.input_enabled = True
        self._engine_generation = 0
        self._tray_icon = None
        self._tray_commands: queue.Queue[str] = queue.Queue()
        self._last_log_text = ""
        self._log_refresh_after_id: str | None = None
        self._input_notice_initialized = False
        self._input_notice_seen: list[str] = []
        self._input_notice_seen_set: set[str] = set()
        self._input_notice_active = False
        self._input_notice_device_key: Any = None
        self._input_notice_last_notified: float | None = None
        self._input_device: dict[str, Any] | None = None
        self._input_device_key: Any = _INPUT_NOTICE_UNSET
        self.protocol("WM_DELETE_WINDOW", self.hide_window)
        self._build_ui()
        self._start_tray()
        self.after(150, self._process_tray_commands)
        self.after(200, self.refresh_microphone_status)
        self.start_engine()
        self._schedule_log_refresh(750)

    def _font(self, size: int, weight: str = "normal", mono: bool = False) -> tuple:
        """统一的暖白中文排版字体，日志等宽区可单独指定等宽族。"""
        from cw_ui import font_spec

        family = self.mono_font_family if mono else self.font_family
        return font_spec(family, size, weight)

    def _configure_vscode_theme(self) -> None:
        """浅色音频控制台主题：浅紫白底、品牌主紫与清晰中文排版。"""
        import tkinter.font as tkfont
        from cw_ui import (
            MONO_FONT_CANDIDATES,
            PALETTE,
            page_padding,
            select_font_family,
            sidebar_width,
        )

        colors = dict(PALETTE)
        colors.setdefault("success", "#167456")
        colors.setdefault("success_bg", "#E7F7EF")
        self.colors = colors
        families = tkfont.families(self)
        self.font_family = select_font_family(families)
        self.mono_font_family = select_font_family(families, MONO_FONT_CANDIDATES)
        self._layout_mode = "wide"
        self._last_window_width = 0
        self._responsive_wraplabels: list[tuple[Any, int]] = []
        selected_fg = readable_foreground(colors["selection"], colors)
        hover_fg = readable_foreground(colors["hover"], colors)
        self._selected_foreground = selected_fg
        self._hover_foreground = hover_fg
        # __init__ 的默认最小宽度偏大；这里放宽下限，窄屏仍可完整操作。
        self.minsize(720, 560)

        self.configure(background=colors["background"])
        self.option_add("*Font", self._font(10))
        self.option_add("*TCombobox*Listbox.background", colors["surface"])
        self.option_add("*TCombobox*Listbox.foreground", colors["text"])
        self.option_add("*TCombobox*Listbox.selectBackground", colors["selection"])
        self.option_add("*TCombobox*Listbox.selectForeground", selected_fg)

        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure(".", background=colors["background"], foreground=colors["text"], font=self._font(10))

        # 容器
        style.configure("TFrame", background=colors["background"])
        style.configure("Header.TFrame", background=colors["panel"])
        style.configure("StatusStrip.TFrame", background=colors["panel"])
        style.configure("Panel.TFrame", background=colors["panel"])
        style.configure("Card.TFrame", background=colors["panel"])
        style.configure("CardInner.TFrame", background=colors["surface"])
        style.configure("Sidebar.TFrame", background=colors["sidebar"])

        # 文字
        style.configure("TLabel", background=colors["background"], foreground=colors["text"], font=self._font(10))
        style.configure("Card.TLabel", background=colors["panel"], foreground=colors["text"], font=self._font(10))
        style.configure("Panel.TLabel", background=colors["panel"], foreground=colors["text"], font=self._font(10))
        style.configure("Title.TLabel", background=colors["panel"], foreground=colors["text"], font=self._font(18, "bold"))
        style.configure("PageTitle.TLabel", background=colors["panel"], foreground=colors["text"], font=self._font(16, "bold"))
        style.configure("Brand.TLabel", background=colors["sidebar"], foreground=colors["mint"], font=self._font(11, "bold"))
        style.configure("Subtitle.TLabel", background=colors["panel"], foreground=colors["muted"], font=self._font(9))
        style.configure("CardTitle.TLabel", background=colors["panel"], foreground=colors["text"], font=self._font(16, "bold"))
        style.configure("CardSubtitle.TLabel", background=colors["panel"], foreground=colors["muted"], font=self._font(9))
        style.configure("Hint.TLabel", background=colors["background"], foreground=colors["muted"], font=self._font(9))
        style.configure("CardHint.TLabel", background=colors["panel"], foreground=colors["muted"], font=self._font(9))
        style.configure("Muted.TLabel", background=colors["background"], foreground=colors["muted"], font=self._font(9))
        style.configure("QuickHint.TLabel", background=colors["panel"], foreground=colors["muted"], font=self._font(9))
        style.configure("QuickSuccess.TLabel", background=colors["success_bg"], foreground=colors["success"], font=self._font(9, "bold"))
        style.configure("QuickError.TLabel", background=colors["panel"], foreground=colors["danger"], font=self._font(9, "bold"))
        style.configure("AccentText.TLabel", background=colors["panel"], foreground=colors["mint_text"], font=self._font(9, "bold"))

        # 状态胶囊：绿色表示在线/可用，红色表示暂停/异常
        style.configure("MicOnline.TLabel", background=colors["success_bg"], foreground=colors["success"], padding=(12, 7), font=self._font(9, "bold"))
        style.configure("MicOffline.TLabel", background=colors["danger_bg"], foreground=colors["danger"], padding=(12, 7), font=self._font(9, "bold"))
        style.configure("Engine.TLabel", background=colors["surface"], foreground=colors["text"], padding=(12, 7), font=self._font(9))

        # 按钮与悬停
        style.configure(
            "TButton", background=colors["surface_alt"], foreground=colors["text"], bordercolor=colors["border"],
            lightcolor=colors["surface_alt"], darkcolor=colors["surface_alt"], borderwidth=1, relief="flat",
            padding=(12, 7), font=self._font(9),
        )
        style.map(
            "TButton",
            background=[("disabled", colors["panel"]), ("pressed", colors["surface_alt"]), ("active", colors["hover"])],
            foreground=[("disabled", colors["subtle"]), ("active", hover_fg)],
            bordercolor=[("active", colors["border_strong"])],
            lightcolor=[("active", colors["border_strong"])],
            darkcolor=[("active", colors["border_strong"])],
        )
        style.configure(
            "Card.TButton", background=colors["surface"], foreground=colors["text"], bordercolor=colors["border"],
            lightcolor=colors["border"], darkcolor=colors["border"], borderwidth=1, relief="flat",
            padding=(11, 6), font=self._font(9),
        )
        style.map(
            "Card.TButton",
            background=[("disabled", colors["panel"]), ("pressed", colors["surface_alt"]), ("active", colors["hover"])],
            foreground=[("disabled", colors["subtle"]), ("active", hover_fg)],
            bordercolor=[("active", colors["border_strong"])],
            lightcolor=[("active", colors["border_strong"])],
            darkcolor=[("active", colors["border_strong"])],
        )
        style.configure(
            "Ghost.TButton", background=colors["panel"], foreground=colors["muted"], bordercolor=colors["panel"],
            lightcolor=colors["panel"], darkcolor=colors["panel"], borderwidth=0, relief="flat",
            padding=(8, 5), font=self._font(9),
        )
        style.map(
            "Ghost.TButton",
            background=[("disabled", colors["panel"]), ("pressed", colors["surface"]), ("active", colors["hover"])],
            foreground=[("disabled", colors["subtle"]), ("active", hover_fg)],
        )
        style.configure(
            "Collapsible.TButton", background=colors["panel"], foreground=colors["mint_text"],
            bordercolor=colors["panel"], lightcolor=colors["panel"], darkcolor=colors["panel"],
            borderwidth=0, relief="flat", anchor="w", padding=(2, 7), font=self._font(10, "bold"),
        )
        style.map(
            "Collapsible.TButton",
            background=[("pressed", colors["surface_alt"]), ("active", colors["surface"])],
            foreground=[("active", colors["mint_hover"])],
        )
        style.configure(
            "Accent.TButton", background=colors["mint"], foreground=colors["ink"], borderwidth=0,
            relief="flat", padding=(14, 8), font=self._font(10, "bold"),
        )
        style.map(
            "Accent.TButton",
            background=[("disabled", colors["surface_alt"]), ("pressed", colors["mint_pressed"]), ("active", colors["mint_hover"])],
            foreground=[("disabled", colors["subtle"]), ("active", colors["ink"])],
        )
        style.configure(
            "InputEnabled.TButton", background=colors["mint"], foreground=colors["ink"], borderwidth=0,
            relief="flat", padding=(13, 8), font=self._font(10, "bold"),
        )
        style.map(
            "InputEnabled.TButton",
            background=[("pressed", colors["mint_pressed"]), ("active", colors["mint_hover"])],
            foreground=[("active", colors["ink"])],
        )
        style.configure(
            "InputPaused.TButton", background=colors["danger_bg"], foreground=colors["danger"],
            bordercolor=colors["danger"], borderwidth=1, relief="flat", padding=(12, 7), font=self._font(10, "bold"),
        )
        style.map(
            "InputPaused.TButton",
            background=[("pressed", colors["danger_pressed"]), ("active", colors["danger"])],
            foreground=[("pressed", colors["ink"]), ("active", colors["ink"])],
            bordercolor=[("pressed", colors["danger_pressed"]), ("active", colors["danger"])],
        )
        style.configure(
            "Danger.TButton", background=colors["panel"], foreground=colors["danger"], bordercolor=colors["border"],
            lightcolor=colors["border"], darkcolor=colors["border"], borderwidth=1, relief="flat",
            padding=(11, 6), font=self._font(9),
        )
        style.map(
            "Danger.TButton",
            background=[("disabled", colors["panel"]), ("pressed", colors["danger_bg"]), ("active", colors["danger_bg"])],
            foreground=[("disabled", colors["subtle"]), ("pressed", colors["danger_hover"]), ("active", colors["danger_hover"])],
            bordercolor=[("active", colors["danger"])],
            lightcolor=[("active", colors["danger"])],
            darkcolor=[("active", colors["danger"])],
        )

        # 输入、下拉、表格
        style.configure(
            "TEntry", fieldbackground=colors["surface"], foreground=colors["text"], bordercolor=colors["border"],
            lightcolor=colors["border"], darkcolor=colors["border"], insertcolor=colors["mint"], padding=(10, 7),
        )
        style.map(
            "TEntry",
            fieldbackground=[("disabled", colors["panel"])],
            foreground=[("disabled", colors["subtle"])],
            bordercolor=[("focus", colors["mint"])],
            lightcolor=[("focus", colors["mint"])],
            darkcolor=[("focus", colors["mint"])],
        )
        style.configure(
            "TCombobox", fieldbackground=colors["surface"], background=colors["surface_alt"],
            foreground=colors["text"], arrowcolor=colors["mint"], bordercolor=colors["border"],
            lightcolor=colors["border"], darkcolor=colors["border"], padding=(8, 6),
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", colors["surface"]), ("disabled", colors["panel"])],
            foreground=[("readonly", colors["text"]), ("disabled", colors["subtle"])],
            background=[("active", colors["hover"]), ("pressed", colors["surface_alt"])],
            selectbackground=[("readonly", colors["selection"])],
            selectforeground=[("readonly", selected_fg)],
            arrowcolor=[("active", colors["mint_hover"]), ("pressed", colors["mint_pressed"])],
            bordercolor=[("focus", colors["mint"])],
            lightcolor=[("focus", colors["mint"])],
            darkcolor=[("focus", colors["mint"])],
        )
        style.configure(
            "Treeview", background=colors["surface"], fieldbackground=colors["surface"], foreground=colors["text"],
            bordercolor=colors["border"], borderwidth=1, relief="flat", rowheight=32, font=self._font(10),
        )
        style.map(
            "Treeview",
            background=[("selected", colors["selection"])],
            foreground=[("selected", selected_fg)],
        )
        style.configure(
            "Treeview.Heading", background=colors["surface_alt"], foreground=colors["muted"], relief="flat",
            font=self._font(9, "bold"), padding=(8, 8),
        )
        style.map(
            "Treeview.Heading",
            background=[("active", colors["hover"])],
            foreground=[("active", hover_fg)],
        )
        style.layout("Flat.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        style.configure(
            "Flat.Treeview", background=colors["surface"], fieldbackground=colors["surface"], foreground=colors["text"],
            bordercolor=colors["border"], borderwidth=1, relief="flat", rowheight=32, font=self._font(10),
        )
        style.map(
            "Flat.Treeview",
            background=[("selected", colors["selection"])],
            foreground=[("selected", selected_fg)],
        )
        style.configure(
            "Flat.Treeview.Heading", background=colors["surface_alt"], foreground=colors["muted"], relief="flat",
            font=self._font(9, "bold"), padding=(8, 8),
        )
        style.map(
            "Flat.Treeview.Heading",
            background=[("active", colors["hover"])],
            foreground=[("active", hover_fg)],
        )

        # 兼容旧控件样式，保持历史界面代码与测试可继续工作
        style.configure("TNotebook", background=colors["background"], borderwidth=0, tabmargins=(0, 0, 0, 0))
        style.configure("TNotebook.Tab", background=colors["surface_alt"], foreground=colors["muted"], padding=(13, 7), borderwidth=0, relief="flat")
        style.map(
            "TNotebook.Tab",
            background=[("selected", colors["surface"]), ("active", colors["hover"])],
            foreground=[("selected", colors["text"]), ("active", hover_fg)],
        )
        style.configure("TLabelframe", background=colors["background"], bordercolor=colors["border"], relief="flat", borderwidth=0)
        style.configure("TLabelframe.Label", background=colors["background"], foreground=colors["text"], font=self._font(10, "bold"))
        style.configure(
            "TScrollbar", background=colors["border_strong"], troughcolor=colors["surface"],
            bordercolor=colors["border"], lightcolor=colors["border_strong"], darkcolor=colors["border_strong"],
            arrowcolor=colors["muted"], relief="flat",
        )
        style.map(
            "TScrollbar",
            background=[("active", colors["mint"]), ("pressed", colors["mint_pressed"])],
            arrowcolor=[("active", colors["ink"]), ("pressed", colors["ink"])],
            bordercolor=[("active", colors["mint_pressed"])],
        )
        style.configure("TSeparator", background=colors["border"])

        # 缓存断点工具，供后续响应式方法复用
        self._sidebar_width_for = sidebar_width
        self._page_padding_for = page_padding

    def _build_ui(self) -> None:
        from cw_ui import page_padding, sidebar_width

        colors = self.colors
        self._current_page: str | None = None
        self._hovered_page: str | None = None
        root = ttk.Frame(self, padding=0)
        root.pack(fill="both", expand=True)
        self._root_frame = root

        # 窄侧栏：品牌、五项导航与离线标记，右侧把主要空间留给音频控制台。
        self._sidebar = tk.Frame(root, background=colors["sidebar"], width=sidebar_width("wide"))
        self._sidebar.pack(side="left", fill="y")
        self._sidebar.pack_propagate(False)
        self._build_sidebar()

        self._main = tk.Frame(root, background=colors["background"])
        self._main.pack(side="left", fill="both", expand=True)
        self._build_console_header()

        self._page_host = ttk.Frame(self._main, padding=page_padding("wide"))
        self._page_host.pack(fill="both", expand=True)
        self.shortcut_tab = ttk.Frame(self._page_host)
        self.recent_tab = ttk.Frame(self._page_host)
        self.words_tab = ttk.Frame(self._page_host)
        self.mapping_tab = ttk.Frame(self._page_host)
        self.logs_tab = ttk.Frame(self._page_host)
        self.system_tab = ttk.Frame(self._page_host)
        self._pages = {
            "recent": self.recent_tab, "logs": self.logs_tab, "shortcuts": self.shortcut_tab,
            "words": self.words_tab, "mappings": self.mapping_tab, "system": self.system_tab,
        }
        self._build_recent()
        self._build_shortcuts()
        self._build_words()
        self._build_mappings()
        self._build_logs()
        self._build_system_settings()
        # 首屏展示最近输出，侧栏第二项为常用词。
        self._show_page("recent")
        self._apply_responsive_layout(860)
        self.bind("<Configure>", self._on_window_configure, add="+")

    def _load_brand_icon_photo(self, size: int = BRAND_ICON_SIZE) -> Any | None:
        """把统一应用图标缩成侧栏品牌徽标；读取或缩放失败时返回 None。"""
        try:
            from core.app_icon import load_tray_image

            image = load_tray_image()
        except Exception:
            return None
        if image is None:
            return None
        try:
            try:
                from PIL import Image

                resample = getattr(Image, "Resampling", Image).LANCZOS
                resized = image.resize((size, size), resample)
            except (ImportError, AttributeError, TypeError):
                resized = image.resize((size, size))
            from PIL import ImageTk

            return ImageTk.PhotoImage(resized)
        except Exception:
            return None

    def _build_sidebar(self) -> None:
        colors = self.colors
        sidebar = self._sidebar
        brand = tk.Frame(sidebar, background=colors["sidebar"])
        brand.pack(fill="x", padx=12, pady=(18, 10))
        self._brand_row = brand
        # 品牌徽标统一使用应用紫色麦克风 ICO，缩到 26px 与品牌名并排。
        self._brand_icon_image = self._load_brand_icon_photo()
        brand_icon = tk.Label(
            brand, background=colors["sidebar"], borderwidth=0, highlightthickness=0,
        )
        if self._brand_icon_image is not None:
            brand_icon.configure(
                image=self._brand_icon_image, width=BRAND_ICON_SIZE, height=BRAND_ICON_SIZE,
            )
        else:
            brand_icon.configure(
                text="●", foreground=colors["mint"], font=self._font(12, "bold"),
                width=2, anchor="center",
            )
        brand_icon.pack(side="left", padx=(0, 8))
        self._brand_icon = brand_icon
        self.brand_label = tk.Label(
            brand, text="本地语音", background=colors["sidebar"], foreground=colors["text"],
            font=self._font(11, "bold"), anchor="w",
        )
        self.brand_label.pack(side="left")

        self._nav_rows: dict[str, tk.Frame] = {}
        self._nav_indicators: dict[str, tk.Frame] = {}
        self._nav_buttons: dict[str, tk.Button] = {}
        nav_items = (
            ("recent", "最近输出"), ("words", "常用词"), ("shortcuts", "快捷键"),
            ("mappings", "转换词"), ("logs", "运行日志"), ("system", "系统设置"),
        )
        for key, label in nav_items:
            row = tk.Frame(sidebar, background=colors["sidebar"])
            row.pack(fill="x", padx=8, pady=3)
            indicator = tk.Frame(row, background=colors["sidebar"], width=3)
            indicator.pack(side="left", fill="y")
            button = RoundedButton(
                row, text=label, command=lambda page=key: self._show_page(page),
                colors=colors, variant="nav", outer_bg=colors["sidebar"],
                font=self._font(10), radius=RADIUS_CONTROL, padx=12, pady=9,
                align="w",
            )
            button.pack(side="left", fill="x", expand=True)
            button.bind("<Enter>", lambda _event, page=key: self._set_nav_hover(page), add="+")
            button.bind("<Leave>", lambda _event: self._set_nav_hover(None), add="+")
            self._nav_rows[key] = row
            self._nav_indicators[key] = indicator
            self._nav_buttons[key] = button

        self._sidebar_footer = tk.Frame(sidebar, background=colors["sidebar"])
        self._sidebar_footer.pack(side="bottom", fill="x", padx=12, pady=(12, 16))
        tk.Frame(self._sidebar_footer, background=colors["border"], height=1).pack(fill="x", pady=(0, 10))
        offline = tk.Frame(self._sidebar_footer, background=colors["sidebar"])
        offline.pack(fill="x")
        tk.Label(
            offline, text="●", background=colors["sidebar"], foreground=colors["mint"],
            font=self._font(9), anchor="w",
        ).pack(side="left", padx=(0, 6))
        tk.Label(
            offline, text="本地 · 离线", background=colors["sidebar"], foreground=colors["mint_text"],
            font=self._font(9, "bold"), anchor="w",
        ).pack(side="left")

    def _build_console_header(self) -> None:
        colors = self.colors
        header = ttk.Frame(self._main, style="Header.TFrame", padding=(18, 14))
        header.pack(fill="x")
        header.columnconfigure(0, weight=1)
        self._header = header
        title_block = ttk.Frame(header, style="Header.TFrame")
        title_block.grid(row=0, column=0, sticky="w", padx=(0, 12))
        self.page_heading = ttk.Label(
            title_block, text="常用词", style="PageTitle.TLabel", font=self._font(16, "bold"),
        )
        self.page_heading.pack(anchor="w")
        self.page_subtitle = ttk.Label(title_block, text="", style="Subtitle.TLabel")
        self.page_subtitle.pack(anchor="w", pady=(3, 0))

        actions = ttk.Frame(header, style="Header.TFrame")
        actions.grid(row=0, column=1, sticky="e")
        # 收音开关是主操作，重启输入引擎降为次级按钮；两者均为圆角 Canvas 按钮。
        self.input_toggle_button = RoundedButton(
            actions, text="收音中", command=self.toggle_input, colors=colors,
            variant="accent", style_name="InputEnabled.TButton", outer_bg=colors["panel"],
            font=self._font(10, "bold"), radius=RADIUS_CARD, padx=14, pady=8, min_width=92,
        )
        self.input_toggle_button.pack(side="right")
        self._restart_button = RoundedButton(
            actions, text="重启输入引擎", command=self.restart_engine, colors=colors,
            variant="card", style_name="Card.TButton", outer_bg=colors["panel"],
            font=self._font(9), radius=RADIUS_CONTROL, padx=12, pady=7,
        )
        self._restart_button.pack(side="right", padx=(0, 10))
        self._refresh_input_toggle()

        # 首屏常驻真实麦克风与引擎状态，不依赖当前页面。
        self._status_strip = ttk.Frame(header, style="StatusStrip.TFrame")
        self._status_strip.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(12, 0))
        self._status_strip.columnconfigure(0, weight=1, uniform="status")
        self._status_strip.columnconfigure(1, weight=1, uniform="status")
        self.mic_status = RoundedLabel(
            self._status_strip, text="麦克风：检测中…", style="MicOnline.TLabel",
            colors=colors, outer_bg=colors["panel"], font=self._font(9, "bold"),
            radius=RADIUS_STATUS, padx=12, pady=7,
        )
        self.mic_status.grid(row=0, column=0, sticky="ew", padx=(0, 6))
        self.status = RoundedLabel(
            self._status_strip, text="正在启动…", style="Engine.TLabel",
            colors=colors, outer_bg=colors["panel"], font=self._font(9),
            radius=RADIUS_STATUS, padx=12, pady=7,
        )
        self.status.grid(row=0, column=1, sticky="ew", padx=(6, 0))

    def _track_wrap(self, label: Any, inset: int = 0) -> Any:
        """登记需要随窗口宽度调整自动换行的说明文字。"""
        self._responsive_wraplabels.append((label, inset))
        return label

    def _set_nav_hover(self, page: str | None) -> None:
        self._hovered_page = page
        self._paint_nav()

    def _paint_nav(self) -> None:
        colors = self.colors
        hover_fg = self._hover_foreground
        for key, button in self._nav_buttons.items():
            selected = key == self._current_page
            hovered = key == self._hovered_page
            if selected:
                bg = colors["mint_bg"]
                fg = colors["mint_text"]
                active_bg = colors["mint_bg"]
                active_fg = colors["mint_text"]
            elif hovered:
                bg = colors["hover"]
                fg = hover_fg
                active_bg = colors["hover"]
                active_fg = hover_fg
            else:
                bg = colors["sidebar"]
                fg = colors["muted"]
                active_bg = colors["hover"]
                active_fg = hover_fg
            button.configure(
                background=bg, foreground=fg, activebackground=active_bg, activeforeground=active_fg,
            )
            self._nav_rows[key].configure(background=bg)
            self._nav_indicators[key].configure(background=colors["mint"] if selected else bg)

    def _on_window_configure(self, event: Any) -> None:
        """窗口缩放时切换响应式布局，窄屏仍能在一屏内完成主要操作。"""
        if event.widget is not self or event.width <= 1 or event.width == self._last_window_width:
            return
        self._last_window_width = event.width
        try:
            self._apply_responsive_layout(event.width)
        except tk.TclError:
            pass

    def _apply_responsive_layout(self, width: int) -> None:
        from cw_ui import layout_mode, page_padding, sidebar_width

        mode = layout_mode(width)
        self._layout_mode = mode
        if not hasattr(self, "_sidebar"):
            return
        side_width = sidebar_width(mode)
        self._sidebar.configure(width=side_width)
        nav_size = 9 if mode == "narrow" else 10
        nav_padx = 10 if mode == "narrow" else 12
        for button in self._nav_buttons.values():
            button.configure(font=self._font(nav_size), padx=nav_padx)
        brand_label = getattr(self, "brand_label", None)
        if brand_label is not None:
            brand_label.configure(font=self._font(10 if mode == "narrow" else 11, "bold"))
        brand_row = getattr(self, "_brand_row", None)
        if brand_row is not None:
            brand_row.pack_configure(
                padx=8 if mode == "narrow" else 12,
                pady=(14, 8) if mode == "narrow" else (18, 10),
            )
        nav_row_padx = 4 if mode == "narrow" else 8
        nav_row_pady = 2 if mode == "narrow" else 3
        for row in getattr(self, "_nav_rows", {}).values():
            row.pack_configure(padx=nav_row_padx, pady=nav_row_pady)
        sidebar_footer = getattr(self, "_sidebar_footer", None)
        if sidebar_footer is not None:
            sidebar_footer.pack_configure(
                padx=8 if mode == "narrow" else 12,
                pady=(10, 12) if mode == "narrow" else (12, 16),
            )
        footer_detail = getattr(self, "_sidebar_footer_detail", None)
        if footer_detail is not None:
            if mode == "narrow":
                footer_detail.pack_forget()
            elif not footer_detail.winfo_manager():
                footer_detail.pack(fill="x", padx=14, pady=(3, 0))
        if hasattr(self, "_header"):
            header_pad = 18 if mode == "wide" else 12
            self._header.configure(padding=(header_pad, 14 if mode == "wide" else 12))
        if hasattr(self, "_page_host"):
            self._page_host.configure(padding=page_padding(mode))
        pad_x = page_padding(mode)[0]
        header_pad = 18 if mode == "wide" else 12
        content_width = max(300, width - side_width - 2 * pad_x - 2 * header_pad)
        for label, inset in self._responsive_wraplabels:
            try:
                label.configure(wraplength=max(150, content_width - inset))
            except (tk.TclError, AttributeError):
                pass
        if hasattr(self, "page_subtitle"):
            subtitle_wrap = content_width if mode == "narrow" else max(180, content_width - 300)
            self.page_subtitle.configure(wraplength=subtitle_wrap)
        status_wrap = max(130, (content_width - 30) // 2)
        for widget in (getattr(self, "mic_status", None), getattr(self, "status", None)):
            if widget is not None:
                try:
                    widget.configure(wraplength=status_wrap)
                except tk.TclError:
                    pass
        if hasattr(self, "_client_words_split"):
            self._layout_word_client(mode)

    def _bind_tree_hover(self, table: ttk.Treeview) -> None:
        """Treeview 行悬停高亮与斑马纹，鼠标移出后恢复。"""
        table.tag_configure(
            "cw_alt", background=self.colors["row_alt"], foreground=self.colors["text"],
        )
        table.tag_configure(
            "cw_hover", background=self.colors["hover"], foreground=self._hover_foreground,
        )
        table.bind("<Motion>", lambda event, widget=table: self._on_tree_motion(widget, event), add="+")
        table.bind("<Leave>", lambda _event, widget=table: self._clear_tree_hover(widget), add="+")

    def _on_tree_motion(self, table: ttk.Treeview, event: Any) -> None:
        item = table.identify_row(event.y)
        previous = getattr(table, "_cw_hover_item", None)
        if item == previous:
            return
        if previous and table.exists(previous):
            tags = tuple(tag for tag in table.item(previous, "tags") if tag != "cw_hover")
            table.item(previous, tags=tags)
        if item:
            tags = tuple(tag for tag in table.item(item, "tags") if tag != "cw_hover")
            table.item(item, tags=(*tags, "cw_hover"))
        table._cw_hover_item = item

    def _clear_tree_hover(self, table: ttk.Treeview) -> None:
        previous = getattr(table, "_cw_hover_item", None)
        if previous and table.exists(previous):
            tags = tuple(tag for tag in table.item(previous, "tags") if tag != "cw_hover")
            table.item(previous, tags=tags)
        table._cw_hover_item = None

    def _row_tags(self, index: int) -> tuple[str, ...]:
        return ("cw_alt",) if index % 2 == 0 else ()

    def _build_recent(self) -> None:
        from cw_history_ui import RecentOutputsPage

        self.recent_page = RecentOutputsPage(self.recent_tab, self, colors=self.colors)
        self.recent_page.pack(fill="both", expand=True)

    def _show_page(self, page: str) -> None:
        """切换页面并更新侧栏选中态与顶部标题，保留旧调用方式。"""
        if page not in self._pages:
            page = "recent"
        self._current_page = page
        for name, frame in self._pages.items():
            frame.pack_forget()
        self._pages[page].pack(fill="both", expand=True)
        meta = {
            "recent": ("最近输出", ""),
            "words": ("常用词", ""),
            "shortcuts": ("快捷键", "管理按住说话、鼠标侧键与触发方式"),
            "mappings": ("转换词", "原词或正则替换；保存后约 0.2 秒热更新"),
            "logs": ("运行日志", "客户端与服务端实时状态；默认不在首屏展示"),
            "system": ("系统设置", "登录自启动与软件更新"),
        }.get(page, (page, ""))
        if hasattr(self, "page_heading"):
            self.page_heading.configure(text=meta[0])
        if page == "words":
            self._refresh_word_heading()
        if hasattr(self, "page_subtitle"):
            subtitle = meta[1]
            self.page_subtitle.configure(text=subtitle)
            if subtitle:
                if not self.page_subtitle.winfo_manager():
                    self.page_subtitle.pack(anchor="w", pady=(3, 0))
            else:
                self.page_subtitle.pack_forget()
        if page == "recent" and hasattr(self, "recent_page"):
            self.recent_page.on_show()
        if hasattr(self, "_nav_buttons"):
            self._paint_nav()

    def _build_shortcuts(self) -> None:
        hint = ttk.Label(
            self.shortcut_tab, text="按住快捷键开始收音，松开后自动上屏；支持键盘与鼠标侧键。", style="Hint.TLabel",
        )
        hint.pack(anchor="w", pady=(0, 8))
        self._track_wrap(hint, 20)
        card_panel = RoundedPanel(
            self.shortcut_tab, colors=self.colors, fill="panel", outline="border",
            outer_bg=self.colors["background"], radius=RADIUS_CARD, padding=(16, 14),
        )
        card_panel.pack(fill="both", expand=True)
        card = card_panel.body
        ttk.Label(card, text="按键绑定", style="CardTitle.TLabel", font=self._font(16, "bold")).pack(anchor="w")
        ttk.Label(card, text="保存后立即热更新，无需重启输入引擎。", style="CardSubtitle.TLabel").pack(anchor="w", pady=(2, 8))

        columns = ("key", "type", "hold", "suppress", "enabled")
        self.shortcut_table = ttk.Treeview(card, columns=columns, show="headings", height=12, style="Flat.Treeview", selectmode="extended")
        headings = {"key": "按键", "type": "类型", "hold": "触发方式", "suppress": "阻塞原按键", "enabled": "启用"}
        for col in columns:
            self.shortcut_table.heading(col, text=headings[col])
            self.shortcut_table.column(col, width=120, minwidth=76, anchor="center", stretch=True)
        self._bind_tree_hover(self.shortcut_table)

        # 操作区先按侧底入队，窄屏只压缩表格高度，按钮保持可点。
        action_row = tk.Frame(card, background=self.colors["panel"])
        action_row.pack(side="bottom", fill="x", pady=(8, 0))
        RoundedButton(
            action_row, text="保存并立即生效", command=self.save_shortcuts, colors=self.colors,
            variant="accent", style_name="Accent.TButton", outer_bg=self.colors["panel"],
            font=self._font(10, "bold"), radius=RADIUS_CONTROL, padx=14, pady=8,
        ).pack(side="right")
        input_row = tk.Frame(card, background=self.colors["panel"])
        input_row.pack(side="bottom", fill="x", pady=(10, 0))
        ttk.Label(input_row, text="按键", style="CardHint.TLabel").pack(side="left", padx=(0, 6))
        self.key_entry = RoundedEntry(
            input_row, colors=self.colors, outer_bg=self.colors["panel"],
            font=self._font(10), radius=RADIUS_FIELD, height=34, width=140,
        )
        self.key_entry.pack(side="left", fill="x", expand=True)
        self.type_var = tk.StringVar(value="keyboard")
        self._shortcut_type_combo = ttk.Combobox(
            input_row, textvariable=self.type_var, values=("keyboard", "mouse"), state="readonly", width=10,
        )
        self._shortcut_type_combo.pack(side="left", padx=6)
        RoundedButton(
            input_row, text="添加", command=self.add_shortcut, colors=self.colors,
            variant="card", style_name="Card.TButton", outer_bg=self.colors["panel"],
            font=self._font(9), radius=RADIUS_CONTROL, padx=12, pady=7,
        ).pack(side="left")
        RoundedButton(
            input_row, text="删除选中", command=self.delete_shortcut, colors=self.colors,
            variant="danger", style_name="Danger.TButton", outer_bg=self.colors["panel"],
            font=self._font(9), radius=RADIUS_CONTROL, padx=12, pady=7,
        ).pack(side="left", padx=(6, 0))
        self.shortcut_table.pack(fill="both", expand=True)
        self.reload_shortcuts()

    def _build_words(self) -> None:
        colors = self.colors
        self._word_values = {"client": read_lines(HOT_FILE), "server": read_lines(SERVER_HOT_FILE)}
        self._word_search: dict[str, tk.StringVar] = {}
        self._word_tables: dict[str, ttk.Treeview] = {}
        self._word_entries: dict[str, ttk.Entry] = {}
        self._word_alias_entries: dict[str, ttk.Entry] = {}
        self._word_undo_stack: list[dict[str, Any]] = []
        self._alias_advanced_open = False
        # 默认只展示常用词；候选词工具保留为按需展开的高级入口。
        self._candidate_user_choice = False
        self._candidate_panel_visible = False
        self._current_word_page = "client"
        self._word_hover: str | None = None
        self._server_word_page_visible = server_hotword_page_visible(ServerConfig.model_type)

        word_switcher = tk.Frame(self.words_tab, background=colors["background"])
        word_switcher.pack(fill="x", pady=(0, 8))
        switch_group = tk.Frame(word_switcher, background=colors["background"])
        switch_group.pack(side="left")
        client_words_tab = ttk.Frame(self.words_tab)
        server_words_tab = ttk.Frame(self.words_tab)
        self._word_pages = {"client": client_words_tab, "server": server_words_tab}
        self._word_nav_buttons: dict[str, tk.Button] = {}
        # 常用词标题已显示总数，不再重复放“常用词”标签。
        server_button = RoundedButton(
            switch_group, text="", command=lambda page="server": self._show_word_page(page),
            colors=colors, variant="card", outer_bg=colors["background"],
            font=self._font(10), radius=RADIUS_CONTROL, padx=14, pady=7,
        )
        self._word_nav_buttons["server"] = server_button
        if self._server_word_page_visible:
            server_button.pack(side="left", padx=(0, 6))
            server_button.bind("<Enter>", lambda _event: self._on_word_nav_hover("server"), add="+")
            server_button.bind("<Leave>", lambda _event: self._on_word_nav_hover(None), add="+")
        self._refresh_word_counts()
        self._candidate_toggle_button = RoundedButton(
            word_switcher, text="候选词工具 ▸", command=self._toggle_candidate_panel,
            colors=colors, variant="ghost", style_name="Ghost.TButton",
            outer_bg=colors["background"], font=self._font(9),
            radius=RADIUS_CONTROL, padx=10, pady=6,
        )
        self._candidate_toggle_button.pack(side="right")

        # 常用词首屏：先快加正确词，再展示词表；高级别名与文章候选按需展开。
        self._build_quick_add(client_words_tab)
        split = ttk.Frame(client_words_tab)
        split.pack(fill="both", expand=True)
        self._client_words_split = split
        split.rowconfigure(0, weight=1)
        split.columnconfigure(0, weight=1)

        main_panel = RoundedPanel(
            split, colors=colors, fill="panel", outline="border",
            outer_bg=colors["background"], radius=RADIUS_CARD, padding=(14, 12),
        )
        self._client_words_main = main_panel
        main_frame = main_panel.body
        # 折叠入口固定在词表下方，先占位再让表格填充剩余空间，窄屏也不会被挤出。
        self._alias_toggle_button = RoundedButton(
            main_frame, text="高级：错识别别名规则  ▸", command=self._toggle_alias_advanced,
            colors=colors, variant="collapsible", style_name="Collapsible.TButton",
            outer_bg=colors["panel"], font=self._font(10, "bold"),
            radius=12, padx=6, pady=7, align="w",
        )
        self._alias_toggle_button.pack(side="bottom", fill="x", pady=(8, 0))
        self._alias_advanced_frame = tk.Frame(main_frame, background=colors["panel"])
        self._build_client_alias_controls(self._alias_advanced_frame)
        self._build_word_table(main_frame, "client", self.save_hotwords, include_inputs=False)
        self._refresh_word_table("client")

        article_panel = RoundedPanel(
            split, colors=colors, fill="panel", outline="border",
            outer_bg=colors["background"], radius=RADIUS_CARD, padding=(14, 12),
        )
        self._article_panel = article_panel
        article = article_panel.body
        article.columnconfigure(0, weight=1)
        ttk.Label(article, text="从文章找低频候选词", style="CardTitle.TLabel", font=self._font(16, "bold")).grid(row=0, column=0, sticky="w")
        ttk.Label(article, text="粘贴文章，提取只出现一次的词。", style="CardSubtitle.TLabel").grid(row=1, column=0, sticky="w", pady=(2, 8))
        self.article_text = tk.Text(
            article, height=10, width=32, wrap="word", background=colors["surface"], foreground=colors["text"],
            insertbackground=colors["mint"], selectbackground=colors["selection"], selectforeground=self._selected_foreground,
            relief="flat", borderwidth=0, highlightthickness=1, highlightbackground=colors["border"],
            highlightcolor=colors["mint"], font=self._font(10),
        )
        self.article_text.grid(row=2, column=0, sticky="nsew")
        article.rowconfigure(2, weight=1)
        row = tk.Frame(article, background=colors["panel"])
        row.grid(row=3, column=0, sticky="ew", pady=6)
        RoundedButton(
            row, text="提取低频候选", command=self.extract_candidates, colors=colors,
            variant="card", style_name="Card.TButton", outer_bg=colors["panel"],
            font=self._font(9), radius=RADIUS_CONTROL, padx=12, pady=7,
        ).pack(side="left")
        RoundedButton(
            row, text="加入选中候选", command=self.add_candidates, colors=colors,
            variant="card", style_name="Card.TButton", outer_bg=colors["panel"],
            font=self._font(9), radius=RADIUS_CONTROL, padx=12, pady=7,
        ).pack(side="right")
        self.candidates = tk.Listbox(
            article, selectmode="extended", height=10, background=colors["surface"], foreground=colors["text"],
            selectbackground=colors["selection"], selectforeground=self._selected_foreground, relief="flat", borderwidth=0,
            highlightthickness=1, highlightbackground=colors["border"], highlightcolor=colors["mint"],
            font=self._font(10), activestyle="none",
        )
        self.candidates.grid(row=4, column=0, sticky="nsew")
        article.rowconfigure(4, weight=1)

        server_panel = RoundedPanel(
            server_words_tab, colors=colors, fill="panel", outline="border",
            outer_bg=colors["background"], radius=RADIUS_CARD, padding=(14, 12),
        )
        server_panel.pack(fill="both", expand=True)
        server_card = server_panel.body
        server_help = ttk.Label(
            server_card, text=server_hotword_help(ServerConfig.model_type, len(self._word_values["server"])),
            style="CardHint.TLabel", justify="left",
        )
        server_help.pack(anchor="w", pady=(0, 8))
        self._track_wrap(server_help, 100)
        self._build_word_table(server_card, "server", self.save_server_hotwords)
        self._show_word_page("client")

    def _show_word_page(self, page: str) -> None:
        """切换常用词/服务端热词分段；Qwen 下服务端页隐藏并回退到常用词。"""
        if page not in self._word_pages:
            page = "client"
        if page == "server" and not getattr(self, "_server_word_page_visible", False):
            page = "client"
        self._current_word_page = page
        for frame in self._word_pages.values():
            frame.pack_forget()
        self._word_pages[page].pack(fill="both", expand=True)
        self._paint_word_nav()

    def _on_word_nav_hover(self, page: str | None) -> None:
        self._word_hover = page
        self._paint_word_nav()

    def _paint_word_nav(self) -> None:
        colors = self.colors
        hover_fg = self._hover_foreground
        for key, button in self._word_nav_buttons.items():
            selected = key == self._current_word_page
            hovered = key == self._word_hover
            bg = colors["mint_bg"] if selected else (colors["hover"] if hovered else colors["surface"])
            fg = colors["mint_text"] if selected else (hover_fg if hovered else colors["muted"])
            active_bg = colors["mint_bg"] if selected else colors["hover"]
            active_fg = colors["mint_text"] if selected else hover_fg
            button.configure(
                background=bg, foreground=fg, activebackground=active_bg, activeforeground=active_fg,
            )

    def _refresh_word_heading(self) -> None:
        if not hasattr(self, "page_heading") or getattr(self, "_current_page", None) != "words":
            return
        count = len(self._word_values.get("client", [])) if hasattr(self, "_word_values") else 0
        self.page_heading.configure(text=f"常用词  ·  {count} 条")

    def _refresh_word_counts(self) -> None:
        if hasattr(self, "_word_values"):
            self._refresh_word_heading()
        if not hasattr(self, "_word_nav_buttons") or not self._word_nav_buttons:
            return
        server_button = self._word_nav_buttons.get("server")
        if server_button is not None:
            server_button.configure(text=f"服务端热词  {len(self._word_values['server'])}")

    def _update_quick_placeholder(self, *_args: Any) -> None:
        placeholder = getattr(self, "quick_word_placeholder", None)
        entry = getattr(self, "quick_word_entry", None)
        if placeholder is None or entry is None:
            return
        focused = False
        try:
            focused = entry.has_focus() if hasattr(entry, "has_focus") else self.focus_get() is entry
        except tk.TclError:
            pass
        visible = not entry.get() and not focused
        try:
            if visible:
                placeholder.place(x=14, rely=0.5, anchor="w")
            else:
                placeholder.place_forget()
        except tk.TclError:
            pass

    def _paste_quick_words(self, event: Any = None) -> str:
        """把剪贴板里的多行内容原样放进快加输入框，交给回车统一去重保存。"""
        try:
            text = self.clipboard_get()
        except tk.TclError:
            return "break"
        try:
            self.quick_word_entry.insert("insert", text)
        except tk.TclError:
            pass
        self._update_quick_placeholder()
        return "break"

    def _build_quick_add(self, parent: ttk.Frame) -> None:
        colors = self.colors
        panel = RoundedPanel(
            parent, colors=colors, fill="panel", outline="border_strong",
            outer_bg=colors["background"], radius=RADIUS_CARD, padding=(12, 8),
        )
        panel.pack(fill="x", pady=(0, 8))
        self._quick_add_card = panel
        card = panel.body
        # 快加卡保持单行：左方提示 + 灰色占位输入 → 添加 → 撤销。
        input_row = tk.Frame(card, background=colors["panel"])
        input_row.pack(fill="x")
        ttk.Label(
            input_row, text="快加", style="AccentText.TLabel",
        ).pack(side="left", padx=(0, 8))
        self._quick_word_var = tk.StringVar()
        self.quick_word_entry = RoundedEntry(
            input_row, textvariable=self._quick_word_var, colors=colors,
            outer_bg=colors["panel"], font=self._font(10), radius=RADIUS_FIELD, height=34,
        )
        self.quick_word_entry.pack(side="left", fill="x", expand=True)
        self.quick_word_placeholder = tk.Label(
            self.quick_word_entry, text="输入正确写法，回车添加",
            background=colors["surface"], foreground=colors["subtle"],
            font=self._font(10), anchor="w",
        )
        self.quick_word_placeholder.bind(
            "<Button-1>", lambda _event: self.quick_word_entry.focus_set(),
        )
        self._quick_word_var.trace_add("write", self._update_quick_placeholder)
        self.quick_word_entry.bind("<FocusIn>", self._update_quick_placeholder, add="+")
        self.quick_word_entry.bind("<FocusOut>", self._update_quick_placeholder, add="+")
        self.quick_word_entry.bind("<Return>", self._quick_add_common_word)
        self.quick_word_entry.bind("<KP_Enter>", self._quick_add_common_word)
        self.quick_word_entry.bind("<Control-z>", self._undo_quick_word)
        self.quick_word_entry.bind("<Control-v>", self._paste_quick_words)
        self.quick_word_entry.bind("<Control-V>", self._paste_quick_words)
        self.quick_word_entry.bind("<<Paste>>", self._paste_quick_words)
        self._quick_add_button = RoundedButton(
            input_row, text="添加", command=self._quick_add_common_word, colors=colors,
            variant="accent", style_name="Accent.TButton", outer_bg=colors["panel"],
            font=self._font(10, "bold"), radius=RADIUS_CONTROL, padx=14, pady=7, min_width=70,
        )
        self._quick_add_button.pack(side="left", padx=(6, 0))
        self.undo_word_button = RoundedButton(
            input_row, text="撤销", command=self._undo_quick_word, colors=colors,
            variant="card", style_name="Card.TButton", outer_bg=colors["panel"],
            font=self._font(9), radius=RADIUS_CONTROL, padx=12, pady=7, state="disabled",
            min_width=58,
        )
        self.undo_word_button.pack(side="left", padx=(6, 0))
        self.quick_add_feedback = ttk.Label(
            card, text="等待输入正确词", style="QuickHint.TLabel", anchor="w", justify="left",
        )
        self.quick_add_feedback.pack(fill="x", pady=(4, 0))
        self._track_wrap(self.quick_add_feedback, 120)
        self._update_quick_placeholder()

    def _build_client_alias_controls(self, parent: ttk.Frame) -> None:
        colors = self.colors
        hint = ttk.Label(
            parent,
            text=(
                "主热词是最终输出；错识别别名填写模型实际听成的文字，多个用 | 分隔。"
                "例如：主热词“子agent”，别名“是 agent | 贼 agent”。"
                "别名会精确强制纠错；只填主热词仍受音素相似度门槛限制。"
            ),
            style="CardHint.TLabel", justify="left",
        )
        hint.pack(anchor="w", pady=(6, 8))
        self._track_wrap(hint, 110)
        inputs = ttk.Frame(parent, style="Card.TFrame")
        inputs.pack(fill="x")
        inputs.columnconfigure(1, weight=1)
        ttk.Label(inputs, text="最终输出（主热词）", style="CardHint.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8), pady=3)
        entry = RoundedEntry(
            inputs, colors=colors, outer_bg=colors["panel"], font=self._font(10),
            radius=RADIUS_FIELD, height=34,
        )
        entry.grid(row=0, column=1, columnspan=3, sticky="ew", pady=3)
        ttk.Label(inputs, text="错识别别名", style="CardHint.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 8), pady=3)
        alias_entry = RoundedEntry(
            inputs, colors=colors, outer_bg=colors["panel"], font=self._font(10),
            radius=RADIUS_FIELD, height=34,
        )
        alias_entry.grid(row=1, column=1, sticky="ew", pady=3)
        ttk.Label(inputs, text="多个用 | 分隔", style="CardHint.TLabel").grid(row=1, column=2, sticky="w", padx=(8, 0), pady=3)
        buttons = tk.Frame(parent, background=colors["panel"])
        buttons.pack(fill="x", pady=(8, 0))
        RoundedButton(
            buttons, text="添加别名规则", command=lambda: self._add_word("client"), colors=colors,
            variant="card", style_name="Card.TButton", outer_bg=colors["panel"],
            font=self._font(9), radius=RADIUS_CONTROL, padx=12, pady=7,
        ).pack(side="left")
        RoundedButton(
            buttons, text="删除选中", command=lambda: self._delete_words("client"), colors=colors,
            variant="danger", style_name="Danger.TButton", outer_bg=colors["panel"],
            font=self._font(9), radius=RADIUS_CONTROL, padx=12, pady=7,
        ).pack(side="left", padx=6)
        ttk.Label(buttons, text="改动自动保存并热更新", style="CardHint.TLabel").pack(side="right")
        self._word_entries["client"] = entry
        self._word_alias_entries["client"] = alias_entry

    def _toggle_alias_advanced(self) -> None:
        self._alias_advanced_open = not self._alias_advanced_open
        if self._alias_advanced_open:
            self._alias_advanced_frame.pack(
                side="bottom", fill="x", pady=(4, 0), before=self._word_tables["client"],
            )
            self._alias_toggle_button.configure(text="高级：错识别别名规则  ▾")
        else:
            self._alias_advanced_frame.pack_forget()
            self._alias_toggle_button.configure(text="高级：错识别别名规则  ▸")
        # 别名列默认隐藏，展开高级区域后才显示。
        self._configure_client_word_columns(self._word_tables["client"])
        self._refresh_word_table("client")

    def _set_quick_feedback(self, message: str, kind: str = "hint") -> None:
        styles = {"hint": "QuickHint.TLabel", "success": "QuickSuccess.TLabel", "error": "QuickError.TLabel"}
        self.quick_add_feedback.configure(text=message, style=styles.get(kind, "QuickHint.TLabel"))

    def _refresh_undo_button(self) -> None:
        state = "normal" if self._word_undo_stack else "disabled"
        self.undo_word_button.configure(state=state)

    def _invalidate_word_undo(self, message: str | None = None) -> None:
        """其他编辑动作改变了词表后，旧快加撤销快照不再安全，清空并给出提示。"""
        if self._word_undo_stack:
            self._word_undo_stack.clear()
            self._refresh_undo_button()
        if message:
            self._set_quick_feedback(message, "hint")

    def _read_hotword_document(self, path: Path) -> str | None:
        """读取热词原始文档；失败时返回 None，避免误覆盖磁盘上的词条与注释。"""
        try:
            return Path(path).read_text(encoding="utf-8")
        except FileNotFoundError:
            return ""
        except OSError:
            return None

    def _write_hotword_document(self, path: Path, content: str) -> None:
        Path(path).write_text(content, encoding="utf-8")

    def _select_word_positions(self, kind: str, positions: Any) -> None:
        """刷新后选中并滚动到指定词条，保证新增或恢复的条目立即可见。"""
        table = self._word_tables.get(kind)
        if table is None:
            return
        wanted = set(positions)
        items = [
            item for item in table.get_children()
            if int(table.item(item, "values")[0]) - 1 in wanted
        ]
        if not items:
            return
        table.selection_set(items)
        table.focus(items[-1])
        table.see(items[-1])

    def _clear_word_search_for_reveal(self, kind: str) -> None:
        """新增条目需要可见时清除旧搜索条件，避免被过滤掉。"""
        search = self._word_search.get(kind)
        if search is not None and search.get().strip():
            search.set("")

    def _quick_add_common_word(self, event: Any = None) -> str | None:
        """回车保存单条或多行快加；自动去重、追加并保留其它词、别名与注释。"""
        from cw_ui import (
            HOTWORD_FILE_HEADER,
            append_hotword_entries,
            parse_hotword_entries,
            parse_quick_add_input,
            split_new_hotword_entries,
        )

        entries = parse_quick_add_input(self.quick_word_entry.get())
        if not entries:
            self._set_quick_feedback("请输入正确词", "error")
            try:
                self.quick_word_entry.focus_set()
            except tk.TclError:
                pass
            return "break" if event is not None else None
        raw_doc = self._read_hotword_document(HOT_FILE)
        if raw_doc is None:
            self._set_quick_feedback("读取热词失败，未保存", "error")
            self.status.configure(text="常用词保存失败，请检查文件权限")
            return "break" if event is not None else None
        disk_entries = parse_hotword_entries(raw_doc)
        existing = disk_entries or self._word_values["client"]
        added, duplicates = split_new_hotword_entries(entries, existing)
        if not added:
            if len(entries) == 1:
                message = f"“{entries[0]}”已在常用词中"
            else:
                message = f"已在常用词中：{len(entries)} 条重复，未新增"
            self._set_quick_feedback(message, "error")
            try:
                self.quick_word_entry.focus_set()
            except tk.TclError:
                pass
            return "break" if event is not None else None
        updated_doc = append_hotword_entries(raw_doc, added, HOTWORD_FILE_HEADER)
        try:
            self._write_hotword_document(HOT_FILE, updated_doc)
        except OSError as exc:
            self._refresh_word_table("client")
            self._set_quick_feedback(f"保存失败，未写入：{exc}", "error")
            self.status.configure(text="常用词保存失败，请检查文件权限")
            return "break" if event is not None else None
        new_values = parse_hotword_entries(updated_doc)
        self._word_values["client"] = new_values
        self._word_undo_stack.append({"kind": "add", "entries": list(added)})
        self.quick_word_entry.delete(0, "end")
        self._clear_word_search_for_reveal("client")
        self._refresh_word_table("client")
        self._refresh_word_counts()
        self._refresh_undo_button()
        start = len(new_values) - len(added)
        self._select_word_positions("client", range(start, len(new_values)))
        if len(added) == 1:
            message = f"已保存“{added[0]}”"
            status = f"已保存常用词“{added[0]}”并热更新"
        else:
            message = f"已保存 {len(added)} 条新词"
            status = f"已保存 {len(added)} 条常用词并热更新"
        if duplicates:
            message += f"，跳过 {len(duplicates)} 条重复"
        self._set_quick_feedback(message, "success")
        self.status.configure(text=status)
        return "break" if event is not None else None

    def _undo_quick_word(self, event: Any = None) -> str | None:
        """撤销最近一次快加、删除或修改，只改动对应行并保留期间的其他编辑。"""
        from cw_ui import (
            parse_hotword_entries,
            remove_hotword_entries,
            replace_hotword_entry_at_index,
            restore_hotword_lines,
        )

        if not self._word_undo_stack:
            self._set_quick_feedback("没有可撤销的记录", "hint")
            return "break" if event is not None else None
        operation = self._word_undo_stack[-1]
        kind = operation.get("kind")
        raw_doc = self._read_hotword_document(HOT_FILE)
        if raw_doc is None:
            self._set_quick_feedback("读取热词失败，未撤销", "error")
            self.status.configure(text="撤销失败，请检查热词文件权限")
            return "break" if event is not None else None
        if kind == "add":
            entries = list(operation.get("entries", []))
            updated_doc, removed = remove_hotword_entries(raw_doc, entries)
            if not removed:
                self._word_undo_stack.pop()
                self._word_values["client"] = parse_hotword_entries(raw_doc)
                self._refresh_word_table("client")
                self._refresh_word_counts()
                self._refresh_undo_button()
                if len(entries) == 1:
                    message = f"“{entries[0]}”已被修改，未撤销"
                else:
                    message = f"{len(entries)} 条均已修改，未撤销"
                self._set_quick_feedback(message, "hint")
                self.status.configure(text=message)
                return "break" if event is not None else None
            try:
                self._write_hotword_document(HOT_FILE, updated_doc)
            except OSError as exc:
                self._set_quick_feedback(f"撤销失败，未写入：{exc}", "error")
                self.status.configure(text="撤销失败，请检查热词文件权限")
                return "break" if event is not None else None
            self._word_undo_stack.pop()
            new_values = parse_hotword_entries(updated_doc)
            self._word_values["client"] = new_values
            self._refresh_word_table("client")
            self._refresh_word_counts()
            self._refresh_undo_button()
            if len(entries) == 1:
                message = f"已撤销添加“{entries[0]}”"
                status = f"已撤销常用词“{entries[0]}”"
            elif len(removed) == len(entries):
                message = f"已撤销添加 {len(removed)} 条"
                status = f"已撤销 {len(removed)} 条常用词"
            else:
                kept = len(entries) - len(removed)
                message = f"已撤销添加 {len(removed)} 条，{kept} 条已修改保留"
                status = f"已撤销 {len(removed)} 条常用词，{kept} 条保留"
            self._set_quick_feedback(message, "success")
            self.status.configure(text=status)
            return "break" if event is not None else None
        if kind == "delete":
            records = list(operation.get("records", []))
            updated_doc, restored = restore_hotword_lines(raw_doc, records)
            if not restored:
                self._word_undo_stack.pop()
                self._word_values["client"] = parse_hotword_entries(raw_doc)
                self._refresh_word_table("client")
                self._refresh_word_counts()
                self._refresh_undo_button()
                self._set_quick_feedback("词条已存在或已变化，未重复恢复", "hint")
                return "break" if event is not None else None
            try:
                self._write_hotword_document(HOT_FILE, updated_doc)
            except OSError as exc:
                self._set_quick_feedback(f"撤销失败，未写入：{exc}", "error")
                self.status.configure(text="撤销失败，请检查热词文件权限")
                return "break" if event is not None else None
            self._word_undo_stack.pop()
            new_values = parse_hotword_entries(updated_doc)
            self._word_values["client"] = new_values
            self._refresh_word_table("client")
            self._refresh_word_counts()
            self._refresh_undo_button()
            restored_positions = [
                index for index, value in enumerate(new_values) if value in set(restored)
            ]
            self._select_word_positions("client", restored_positions)
            self._set_quick_feedback(f"已撤销删除 {len(restored)} 条", "success")
            self.status.configure(text=f"已撤销删除 {len(restored)} 条常用词")
            return "break" if event is not None else None
        if kind == "edit":
            old_entry = operation.get("old_entry", "")
            new_entry = operation.get("new_entry", "")
            current_entries = parse_hotword_entries(raw_doc)
            index = int(operation.get("index", 0))
            if not (0 <= index < len(current_entries) and current_entries[index] == new_entry):
                index = current_entries.index(new_entry) if new_entry in current_entries else -1
            updated_doc, ok = replace_hotword_entry_at_index(raw_doc, index, old_entry) if index >= 0 else (raw_doc, False)
            if not ok:
                self._word_undo_stack.pop()
                self._word_values["client"] = current_entries
                self._refresh_word_table("client")
                self._refresh_word_counts()
                self._refresh_undo_button()
                self._set_quick_feedback("词条已被再次修改，未撤销", "hint")
                return "break" if event is not None else None
            try:
                self._write_hotword_document(HOT_FILE, updated_doc)
            except OSError as exc:
                self._set_quick_feedback(f"撤销失败，未写入：{exc}", "error")
                self.status.configure(text="撤销失败，请检查热词文件权限")
                return "break" if event is not None else None
            self._word_undo_stack.pop()
            new_values = parse_hotword_entries(updated_doc)
            self._word_values["client"] = new_values
            self._refresh_word_table("client")
            self._refresh_word_counts()
            self._refresh_undo_button()
            self._select_word_positions("client", [index])
            self._set_quick_feedback("已撤销修改", "success")
            self.status.configure(text="已撤销词条修改并自动保存")
            return "break" if event is not None else None
        self._word_undo_stack.pop()
        self._refresh_undo_button()
        return "break" if event is not None else None

    def _toggle_candidate_panel(self) -> None:
        self._candidate_user_choice = not self._candidate_panel_visible
        self._layout_word_client(self._layout_mode)

    def _layout_word_client(self, mode: str) -> None:
        """宽屏词表与候选工具并排；窄屏候选工具独占内容区，可一键返回词表。"""
        if not hasattr(self, "_client_words_split"):
            return
        split = self._client_words_split
        main = self._client_words_main
        article = self._article_panel
        if self._candidate_user_choice is None:
            visible = False
        else:
            visible = bool(self._candidate_user_choice)
        self._candidate_panel_visible = visible
        article.grid_remove()
        main.grid_remove()
        split.rowconfigure(0, weight=1)
        split.columnconfigure(0, weight=1)
        split.columnconfigure(1, weight=0)
        if mode == "wide":
            main.grid(row=0, column=0, sticky="nsew")
            if visible:
                article.grid(row=0, column=1, sticky="nsew", padx=(12, 0))
        elif visible:
            article.grid(row=0, column=0, sticky="nsew")
        else:
            main.grid(row=0, column=0, sticky="nsew")
        quick_card = getattr(self, "_quick_add_card", None)
        if quick_card is not None:
            if mode != "wide" and visible:
                quick_card.pack_forget()
            elif not quick_card.winfo_manager():
                quick_card.pack(fill="x", pady=(0, 10), before=split)
        toggle_text = "返回常用词  ◂" if visible else "候选词工具  ▸"
        if mode == "wide" and visible:
            toggle_text = "收起候选词  ▾"
        self._candidate_toggle_button.configure(text=toggle_text)

    def _build_word_table(self, parent: ttk.Widget, kind: str, save_command, *, include_inputs: bool = True) -> None:
        colors = self.colors
        search_row = tk.Frame(parent, background=colors["panel"])
        search_row.pack(fill="x", pady=(0, 8))
        ttk.Label(search_row, text="搜索", style="CardHint.TLabel").pack(side="left", padx=(0, 6))
        search = tk.StringVar()
        search.trace_add("write", lambda *_: self._refresh_word_table(kind))
        search_entry = RoundedEntry(
            search_row, textvariable=search, colors=colors, outer_bg=colors["panel"],
            font=self._font(10), radius=RADIUS_FIELD, height=34,
        )
        search_entry.pack(side="left", fill="x", expand=True)
        RoundedButton(
            search_row, text="清除", command=lambda: search.set(""), colors=colors,
            variant="ghost", style_name="Ghost.TButton", outer_bg=colors["panel"],
            font=self._font(9), radius=RADIUS_CONTROL, padx=10, pady=6,
        ).pack(side="left", padx=(6, 0))
        self._word_search[kind] = search
        self._word_search_entries = getattr(self, "_word_search_entries", {})
        self._word_search_entries[kind] = search_entry

        columns = ("number", "part0") if kind == "client" else ("number", "word")
        table = ttk.Treeview(parent, columns=columns, show="headings", selectmode="extended", style="Flat.Treeview", height=4)
        table.heading("number", text="#")
        table.column("number", width=45, minwidth=38, anchor="center", stretch=False)
        if kind == "client":
            self._configure_client_word_columns(table)
        else:
            table.heading("word", text="热词")
            table.column("word", width=480, minwidth=200, anchor="w")
        table.bind("<Double-1>", lambda event: self._edit_word(kind, event))
        if kind == "client":
            table.bind("<Delete>", lambda event: self._delete_words("client", event))
            table.bind("<Control-z>", self._undo_quick_word)
        self._bind_tree_hover(table)
        self._word_tables[kind] = table

        # 固定操作区先按 side=bottom 入队，窄屏时表格收缩而按钮不会被挤出窗口。
        if include_inputs and kind == "client":
            legacy_box = tk.Frame(parent, background=colors["panel"])
            legacy_box.pack(side="bottom", fill="x")
            self._build_client_alias_controls(legacy_box)
        elif include_inputs:
            controls = tk.Frame(parent, background=colors["panel"])
            controls.pack(side="bottom", fill="x", pady=(8, 0))
            RoundedButton(
                controls, text="添加", command=lambda: self._add_word(kind), colors=colors,
                variant="card", style_name="Card.TButton", outer_bg=colors["panel"],
                font=self._font(9), radius=RADIUS_CONTROL, padx=12, pady=7,
            ).pack(side="left")
            RoundedButton(
                controls, text="删除选中", command=lambda: self._delete_words(kind), colors=colors,
                variant="danger", style_name="Danger.TButton", outer_bg=colors["panel"],
                font=self._font(9), radius=RADIUS_CONTROL, padx=12, pady=7,
            ).pack(side="left", padx=6)
            save_label = "保存并重启识别引擎" if server_hotword_supported(ServerConfig.model_type) else "保存（当前引擎不使用）"
            RoundedButton(
                controls, text=save_label, command=save_command, colors=colors,
                variant="accent", style_name="Accent.TButton", outer_bg=colors["panel"],
                font=self._font(10, "bold"), radius=RADIUS_CONTROL, padx=14, pady=8,
            ).pack(side="right")
            inputs = tk.Frame(parent, background=colors["panel"])
            inputs.pack(side="bottom", fill="x", pady=(8, 0))
            ttk.Label(inputs, text="新增热词", style="CardHint.TLabel").pack(side="left", padx=(0, 8))
            entry = RoundedEntry(
                inputs, colors=colors, outer_bg=colors["panel"], font=self._font(10),
                radius=RADIUS_FIELD, height=34,
            )
            entry.pack(side="left", fill="x", expand=True)
            self._word_entries[kind] = entry
        table.pack(fill="both", expand=True)
        self._refresh_word_table(kind)

    def _refresh_word_table(self, kind: str) -> None:
        table = self._word_tables[kind]
        if kind == "client":
            self._configure_client_word_columns(table)
        table.delete(*table.get_children())
        keyword = self._word_search[kind].get().strip().casefold()
        table._cw_hover_item = None
        for number, word in enumerate(self._word_values[kind], start=1):
            if not keyword or keyword in word.casefold():
                tags = self._row_tags(number)
                if kind == "client":
                    parts = [part.strip() for part in word.split("|")]
                    visible_parts = max(1, len(table["columns"]) - 1)
                    table.insert("", "end", values=(number, *parts[:visible_parts]), tags=tags)
                else:
                    table.insert("", "end", values=(number, word), tags=tags)

    def _configure_client_word_columns(self, table: ttk.Treeview) -> None:
        """默认只显示主热词列；展开高级别名区域后才按最长纠错组显示别名列。"""
        if getattr(self, "_alias_advanced_open", False):
            part_count = max(1, *(len(word.split("|")) for word in self._word_values.get("client", [])))
        else:
            part_count = 1
        columns = ("number", *(f"part{index}" for index in range(part_count)))
        if tuple(table["columns"]) == columns:
            return
        table.configure(columns=columns)
        table.heading("number", text="#")
        table.column("number", width=45, anchor="center", stretch=False)
        for index in range(part_count):
            column = f"part{index}"
            table.heading(column, text="主热词" if index == 0 else f"别名 {index}")
            table.column(column, width=175 if index == 0 else 150, minwidth=80, stretch=True)

    def _add_word(self, kind: str) -> None:
        word = self._word_entries[kind].get().strip()
        if kind == "client":
            aliases = self._word_alias_entries[kind].get().strip()
            word = build_client_hotword_entry(word, aliases)
        if not word:
            if kind == "client":
                self._set_quick_feedback("请先填写最终输出（主热词）。", "error")
            return
        if word in self._word_values[kind]:
            if kind == "client":
                self._set_quick_feedback(f"“{word}”已在常用词中。", "error")
            return
        if kind == "client":
            from cw_ui import (
                HOTWORD_FILE_HEADER, append_hotword_entry, parse_hotword_entries,
            )
            raw_doc = self._read_hotword_document(HOT_FILE)
            if raw_doc is None:
                self._set_quick_feedback("读取热词失败，未保存", "error")
                self.status.configure(text="常用词保存失败，请检查文件权限")
                return
            updated_doc = append_hotword_entry(raw_doc, word, HOTWORD_FILE_HEADER)
            try:
                self._write_hotword_document(HOT_FILE, updated_doc)
            except OSError as exc:
                self._set_quick_feedback(f"保存失败，未写入：{exc}", "error")
                self.status.configure(text="常用词保存失败，请检查文件权限")
                return
            new_values = parse_hotword_entries(updated_doc)
            self._word_values["client"] = new_values
            self._word_undo_stack.append({"kind": "add", "entries": [word]})
            self._word_entries[kind].delete(0, "end")
            self._word_alias_entries[kind].delete(0, "end")
            self._clear_word_search_for_reveal("client")
            self._refresh_word_table(kind)
            self._refresh_word_counts()
            self._refresh_undo_button()
            self._select_word_positions("client", [len(new_values) - 1])
            self._set_quick_feedback(f"已保存“{word}”", "success")
            self.status.configure(text="纠错热词已添加并自动保存")
            return
        self._word_values[kind].append(word)
        self._word_entries[kind].delete(0, "end")
        self._invalidate_word_undo("词表已修改，点击保存并热更新后生效。")
        self._refresh_word_table(kind)
        self._refresh_word_counts()

    def _delete_words(self, kind: str, event: Any = None) -> str | None:
        table = self._word_tables[kind]
        selected_items = table.selection()
        positions = sorted({
            int(table.item(item, "values")[0]) - 1 for item in selected_items
        })
        if not positions:
            return "break" if event is not None else None
        if kind == "client":
            from cw_ui import parse_hotword_entries, remove_hotword_entries_at_indexes
            raw_doc = self._read_hotword_document(HOT_FILE)
            if raw_doc is None:
                self._set_quick_feedback("读取热词失败，未删除", "error")
                self.status.configure(text="删除失败，请检查热词文件权限")
                return "break" if event is not None else None
            updated_doc, records = remove_hotword_entries_at_indexes(raw_doc, positions)
            if not records:
                self._word_values["client"] = parse_hotword_entries(raw_doc)
                self._refresh_word_table("client")
                self._refresh_word_counts()
                self._set_quick_feedback("选中的词条已不存在", "hint")
                return "break" if event is not None else None
            try:
                self._write_hotword_document(HOT_FILE, updated_doc)
            except OSError as exc:
                self._set_quick_feedback(f"删除失败，未写入：{exc}", "error")
                self.status.configure(text="删除失败，请检查热词文件权限")
                return "break" if event is not None else None
            self._word_values["client"] = parse_hotword_entries(updated_doc)
            self._word_undo_stack.append({"kind": "delete", "records": records})
            self._refresh_word_table("client")
            self._refresh_word_counts()
            self._refresh_undo_button()
            self._set_quick_feedback(f"已删除 {len(records)} 条并自动保存", "success")
            self.status.configure(text=f"已删除 {len(records)} 条常用词并自动保存")
            return "break" if event is not None else None
        self._word_values[kind] = [
            word for index, word in enumerate(self._word_values[kind])
            if index not in set(positions)
        ]
        self._invalidate_word_undo(f"已删除 {len(positions)} 条；点击保存并热更新后生效。")
        self._refresh_word_table(kind)
        self._refresh_word_counts()
        return "break" if event is not None else None

    def _edit_word(self, kind: str, event) -> None:
        """双击词条即可编辑；搜索筛选状态不会影响实际词库。"""
        table = self._word_tables[kind]
        item = table.identify_row(event.y)
        if not item:
            return
        if kind == "client":
            self._edit_client_word_cell(item, table.identify_column(event.x))
            return
        values = table.item(item, "values")
        if len(values) < 2:
            return
        original = values[1]
        replacement = simpledialog.askstring("编辑热词", "热词：", initialvalue=original, parent=self)
        if replacement is None:
            return
        replacement = replacement.strip()
        if not replacement:
            messagebox.showwarning("热词不能为空", "请填写热词，或使用“删除选中”。", parent=self)
            return
        if replacement != original and replacement in self._word_values[kind]:
            messagebox.showwarning("热词重复", f"“{replacement}”已在词库中。", parent=self)
            return
        position = self._word_values[kind].index(original)
        self._word_values[kind][position] = replacement
        self._invalidate_word_undo()
        self._refresh_word_table(kind)
        self.status.configure(text="热词已修改；点击保存后生效")

    def _edit_client_word_cell(self, item: str, column: str) -> None:
        """双击改目标词并自动保存；隐藏的别名黑名单原样保留。"""
        from cw_ui import (
            hotword_primary,
            parse_hotword_entries,
            replace_hotword_entry_at_index,
            replace_hotword_target,
        )

        if not column.startswith("#") or column == "#1":
            return
        table = self._word_tables["client"]
        values = table.item(item, "values")
        try:
            position = int(values[0]) - 1
        except (IndexError, ValueError):
            return
        if not (0 <= position < len(self._word_values["client"])):
            return
        original = self._word_values["client"][position]
        parts = [part.strip() for part in original.split("|")]
        part_index = int(column[1:]) - 2
        if part_index < 0:
            return
        initial = parts[part_index] if part_index < len(parts) else ""
        replacement = simpledialog.askstring(
            "编辑目标词" if part_index == 0 else "编辑纠错热词",
            "目标词：" if part_index == 0 else f"别名 {part_index}（留空可删除）：",
            initialvalue=initial,
            parent=self,
        )
        if replacement is None:
            return
        replacement = replacement.strip()
        if part_index == 0 and not replacement:
            messagebox.showwarning("主热词不能为空", "请填写主热词；如需删除整条规则请使用 Delete 或“删除选中”。", parent=self)
            return
        if part_index == 0:
            updated = replace_hotword_target(original, replacement)
        else:
            new_parts = list(parts)
            if part_index < len(new_parts):
                if replacement:
                    new_parts[part_index] = replacement
                else:
                    new_parts.pop(part_index)
            elif replacement:
                new_parts.append(replacement)
            updated = " | ".join(part for part in new_parts if part)
        if updated == original:
            return
        if updated in self._word_values["client"]:
            messagebox.showwarning("热词重复", f"“{updated}”已在词库中。", parent=self)
            return
        if part_index == 0:
            target = hotword_primary(updated)
            for index, existing in enumerate(self._word_values["client"]):
                if index != position and hotword_primary(existing) == target:
                    messagebox.showwarning("热词重复", f"“{target}”已在词库中。", parent=self)
                    return
        raw_doc = self._read_hotword_document(HOT_FILE)
        if raw_doc is None:
            self._set_quick_feedback("读取热词失败，未保存修改", "error")
            self.status.configure(text="修改失败，请检查热词文件权限")
            return
        updated_doc, ok = replace_hotword_entry_at_index(raw_doc, position, updated)
        if not ok:
            self._word_values["client"] = parse_hotword_entries(raw_doc)
            self._refresh_word_table("client")
            self._refresh_word_counts()
            self._set_quick_feedback("目标词条已变化，请重新双击编辑", "hint")
            return
        try:
            self._write_hotword_document(HOT_FILE, updated_doc)
        except OSError as exc:
            self._set_quick_feedback(f"保存失败，未写入：{exc}", "error")
            self.status.configure(text="修改失败，请检查热词文件权限")
            return
        self._word_values["client"] = parse_hotword_entries(updated_doc)
        self._word_undo_stack.append({
            "kind": "edit", "index": position,
            "old_entry": original, "new_entry": updated,
        })
        self._configure_client_word_columns(table)
        self._refresh_word_table("client")
        self._refresh_word_counts()
        self._refresh_undo_button()
        self._select_word_positions("client", [position])
        self._set_quick_feedback(f"已自动保存“{replacement}”", "success")
        self.status.configure(text="纠错热词已修改并自动保存")

    def _build_mappings(self) -> None:
        hint = ttk.Label(
            self.mapping_tab, text="左列为原词或正则，右列为替换文字；双击单元格可编辑，保存后客户端约 0.2 秒内热更新。",
            style="Hint.TLabel", justify="left",
        )
        hint.pack(anchor="w", pady=(0, 8))
        self._track_wrap(hint, 20)
        self._rule_preserved, self._rule_values = read_rule_rows(RULE_FILE)
        colors = self.colors
        panel = RoundedPanel(
            self.mapping_tab, colors=colors, fill="panel", outline="border",
            outer_bg=colors["background"], radius=RADIUS_CARD, padding=(14, 12),
        )
        panel.pack(fill="both", expand=True)
        card = panel.body
        ttk.Label(card, text="转换词规则", style="CardTitle.TLabel", font=self._font(16, "bold")).pack(anchor="w")
        ttk.Label(card, text="按规则把识别结果替换为指定文字；保留原注释，仅修改规则行。", style="CardSubtitle.TLabel").pack(anchor="w", pady=(2, 8))

        self.rule_search = tk.StringVar()
        self.rule_search.trace_add("write", lambda *_: self._refresh_rule_table())
        search_row = tk.Frame(card, background=colors["panel"])
        search_row.pack(fill="x", pady=(0, 8))
        ttk.Label(search_row, text="搜索", style="CardHint.TLabel").pack(side="left", padx=(0, 6))
        RoundedEntry(
            search_row, textvariable=self.rule_search, colors=colors, outer_bg=colors["panel"],
            font=self._font(10), radius=RADIUS_FIELD, height=34,
        ).pack(side="left", fill="x", expand=True)
        RoundedButton(
            search_row, text="清除", command=lambda: self.rule_search.set(""), colors=colors,
            variant="ghost", style_name="Ghost.TButton", outer_bg=colors["panel"],
            font=self._font(9), radius=RADIUS_CONTROL, padx=10, pady=6,
        ).pack(side="left", padx=(6, 0))

        self.rule_table = ttk.Treeview(
            card, columns=("source", "replacement"), show="headings", selectmode="extended", style="Flat.Treeview", height=10,
        )
        self.rule_table.heading("source", text="原词 / 正则")
        self.rule_table.heading("replacement", text="替换为")
        self.rule_table.column("source", width=360, minwidth=140, stretch=True)
        self.rule_table.column("replacement", width=280, minwidth=120, stretch=True)
        self.rule_table.bind("<Double-1>", self._edit_rule_cell)
        self._bind_tree_hover(self.rule_table)

        controls = tk.Frame(card, background=colors["panel"])
        controls.pack(side="bottom", fill="x", pady=(8, 0))
        RoundedButton(
            controls, text="添加", command=self._add_rule, colors=colors,
            variant="card", style_name="Card.TButton", outer_bg=colors["panel"],
            font=self._font(9), radius=RADIUS_CONTROL, padx=12, pady=7,
        ).pack(side="left")
        RoundedButton(
            controls, text="删除选中", command=self._delete_rules, colors=colors,
            variant="danger", style_name="Danger.TButton", outer_bg=colors["panel"],
            font=self._font(9), radius=RADIUS_CONTROL, padx=12, pady=7,
        ).pack(side="left", padx=6)
        RoundedButton(
            controls, text="保存并热更新", command=self.save_mappings, colors=colors,
            variant="accent", style_name="Accent.TButton", outer_bg=colors["panel"],
            font=self._font(10, "bold"), radius=RADIUS_CONTROL, padx=14, pady=8,
        ).pack(side="right")
        inputs = tk.Frame(card, background=colors["panel"])
        inputs.pack(side="bottom", fill="x", pady=(10, 0))
        inputs.columnconfigure(0, weight=1, uniform="rule")
        inputs.columnconfigure(1, weight=1, uniform="rule")
        ttk.Label(inputs, text="原词 / 正则", style="CardHint.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(inputs, text="替换为（可留空）", style="CardHint.TLabel").grid(row=0, column=1, sticky="w", padx=(8, 0))
        self.rule_source_entry = RoundedEntry(
            inputs, colors=colors, outer_bg=colors["panel"], font=self._font(10),
            radius=RADIUS_FIELD, height=34,
        )
        self.rule_source_entry.grid(row=1, column=0, sticky="ew", pady=(3, 0))
        self.rule_replacement_entry = RoundedEntry(
            inputs, colors=colors, outer_bg=colors["panel"], font=self._font(10),
            radius=RADIUS_FIELD, height=34,
        )
        self.rule_replacement_entry.grid(row=1, column=1, sticky="ew", padx=(8, 0), pady=(3, 0))
        self.rule_table.pack(fill="both", expand=True)
        self._refresh_rule_table()

    def _build_system_settings(self) -> None:
        colors = self.colors
        hint = ttk.Label(
            self.system_tab, text="管理器仅在当前 Windows 用户登录后自动运行，不需要管理员权限。",
            style="Hint.TLabel", justify="left",
        )
        hint.pack(anchor="w", pady=(0, 10))
        self._track_wrap(hint, 20)

        startup_panel = RoundedPanel(
            self.system_tab, colors=colors, fill="panel", outline="border",
            outer_bg=colors["background"], radius=RADIUS_CARD, padding=(18, 16),
        )
        startup_panel.pack(fill="x")
        card = startup_panel.body
        ttk.Label(card, text="01  /  启动", style="AccentText.TLabel").pack(anchor="w")
        ttk.Label(card, text="随系统启动", style="CardTitle.TLabel", font=self._font(16, "bold")).pack(anchor="w", pady=(6, 0))
        self.startup_detail = ttk.Label(card, text="", style="CardHint.TLabel", anchor="w", justify="left")
        self.startup_detail.pack(anchor="w", pady=(5, 12))
        self._track_wrap(self.startup_detail, 100)
        self.startup_button = RoundedButton(
            card, command=self.toggle_startup, colors=colors, variant="accent",
            style_name="Accent.TButton", outer_bg=colors["panel"], font=self._font(10, "bold"),
            radius=RADIUS_CONTROL, padx=14, pady=8,
        )
        self.startup_button.pack(anchor="w")
        self._refresh_startup_setting()

        update_panel = RoundedPanel(
            self.system_tab, colors=colors, fill="panel", outline="border",
            outer_bg=colors["background"], radius=RADIUS_CARD, padding=(18, 16),
        )
        update_panel.pack(fill="x", pady=(12, 0))
        update_card = update_panel.body
        ttk.Label(update_card, text="02  /  更新", style="AccentText.TLabel").pack(anchor="w")
        ttk.Label(update_card, text="软件更新", style="CardTitle.TLabel", font=self._font(16, "bold")).pack(anchor="w", pady=(6, 0))
        self.update_detail = ttk.Label(update_card, text="", style="CardHint.TLabel", anchor="w", justify="left")
        self.update_detail.pack(anchor="w", pady=(5, 12))
        self._track_wrap(self.update_detail, 100)
        self.update_button = RoundedButton(
            update_card, text="检查更新", command=self.check_for_updates, colors=colors,
            variant="accent", style_name="Accent.TButton", outer_bg=colors["panel"],
            font=self._font(10, "bold"), radius=RADIUS_CONTROL, padx=14, pady=8,
        )
        self.update_button.pack(anchor="w")
        self._refresh_update_setting()

    def _refresh_startup_setting(self) -> None:
        enabled = is_startup_enabled()
        self.startup_detail.configure(text="已启用：登录后自动启动本地输入管理器。" if enabled else "未启用：需要手动运行 install.bat 或 run.bat。")
        self.startup_button.configure(text="关闭随系统启动" if enabled else "开启随系统启动")

    def toggle_startup(self) -> None:
        enabled = not is_startup_enabled()
        try:
            set_startup_enabled(enabled)
        except OSError as exc:
            messagebox.showerror("启动项设置失败", f"无法修改当前用户的 Windows 启动项：\n{exc}", parent=self)
            return
        self._refresh_startup_setting()
        self.status.configure(text="已开启随系统启动" if enabled else "已关闭随系统启动")

    def _refresh_update_setting(self) -> None:
        info = load_release_info()
        if not info.update_enabled:
            self.update_detail.configure(text="当前为源码开发目录；不会自动覆盖本地代码。请使用 git pull 获取更新。")
            self.update_button.configure(state="disabled")
            return
        if is_installed():
            self.update_detail.configure(text=f"当前版本：{info.tag}。可安全下载并安装最新正式版。")
        else:
            self.update_detail.configure(text=f"当前绿色版：{info.tag}。可检查新版本；绿色包不会自动覆盖原目录。")
        self.update_button.configure(state="normal")

    def check_for_updates(self) -> None:
        info = load_release_info()
        if not info.update_enabled:
            return
        self.update_button.configure(state="disabled")
        self.status.configure(text="正在检查 GitHub 最新 Release…")
        import threading

        def worker() -> None:
            try:
                candidate = check_for_update(info)
            except UpdateCheckError as exc:
                self.after(0, lambda: self._update_check_failed(str(exc)))
                return
            self.after(0, lambda: self._update_check_done(candidate))

        threading.Thread(target=worker, name="capswriter-update-check", daemon=True).start()

    def _update_check_failed(self, detail: str) -> None:
        self.update_button.configure(state="normal")
        self.status.configure(text="检查更新失败，请检查网络后重试")
        messagebox.showerror("无法检查更新", detail, parent=self)

    def _update_check_done(self, candidate) -> None:
        self.update_button.configure(state="normal")
        if candidate is None:
            self.status.configure(text="当前已经是最新版本")
            messagebox.showinfo("CapsWriter 更新", "当前已经是最新版本。", parent=self)
            return
        if not is_installed():
            self.status.configure(text=f"发现新绿色版 {candidate.tag}")
            messagebox.showinfo(
                "发现新版本",
                f"发现 {candidate.tag}。绿色包为避免覆盖你可能修改过的文件，不会自动替换原目录。\n\n"
                f"请到发布页下载新的绿色包：\n{candidate.release_url}",
                parent=self,
            )
            return
        approved = messagebox.askyesno(
            "发现新版本",
            f"发现 {candidate.tag}。现在下载、校验并安装吗？\n\n"
            "更新时会先停止当前识别引擎，完成后自动启动新版。",
            parent=self,
        )
        if approved:
            self._start_software_update(candidate)

    def _start_software_update(self, candidate) -> None:
        helper = ROOT_DIR / "CapsWriter-Update.exe"
        restart_exe = ROOT_DIR / "start_manager.exe"
        if not helper.is_file() or not restart_exe.is_file():
            messagebox.showerror("无法更新", "当前安装包缺少更新组件，请手动下载安装最新版本。", parent=self)
            return
        try:
            # 安装包会覆盖应用目录。先把更新助手拷到临时目录再执行，避免 Windows
            # 因 CapsWriter-Update.exe 仍在运行而拒绝替换当前版本。
            import shutil
            import tempfile
            safe_tag = re.sub(r"[^A-Za-z0-9._-]", "_", candidate.tag)
            staged_helper = Path(tempfile.gettempdir()) / f"CapsWriter-Update-{safe_tag}.exe"
            shutil.copy2(helper, staged_helper)
            self.stop_engine()
            subprocess.Popen(
                [
                    str(staged_helper),
                    "--tag", candidate.tag,
                    "--installer-url", candidate.installer_url,
                    "--checksum-url", candidate.checksum_url,
                    "--asset-name", INSTALLER_ASSET,
                    "--restart-exe", str(restart_exe),
                ],
                cwd=str(ROOT_DIR),
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as exc:
            messagebox.showerror("无法启动更新", str(exc), parent=self)
            return
        self.status.configure(text="更新助手已启动，正在关闭当前版本…")
        self.after(100, self.shutdown)

    def _refresh_rule_table(self) -> None:
        self.rule_table.delete(*self.rule_table.get_children())
        self.rule_table._cw_hover_item = None
        keyword = self.rule_search.get().strip().casefold()
        for index, (source, replacement) in enumerate(self._rule_values, start=1):
            if not keyword or keyword in source.casefold() or keyword in replacement.casefold():
                self.rule_table.insert("", "end", values=(source, replacement), tags=self._row_tags(index))

    def _add_rule(self) -> None:
        source = self.rule_source_entry.get().strip()
        replacement = self.rule_replacement_entry.get().strip()
        if not source:
            messagebox.showwarning("原词不能为空", "请填写原词或正则表达式。", parent=self)
            return
        if any(existing == source for existing, _ in self._rule_values):
            messagebox.showwarning("原词重复", f"“{source}”已有转换规则。", parent=self)
            return
        self._rule_values.append((source, replacement))
        self.rule_source_entry.delete(0, "end"); self.rule_replacement_entry.delete(0, "end")
        self._refresh_rule_table()
        self.status.configure(text="转换词已加入；点击保存并热更新后生效")

    def _delete_rules(self) -> None:
        selected = {tuple(self.rule_table.item(item, "values")) for item in self.rule_table.selection()}
        if selected:
            self._rule_values = [rule for rule in self._rule_values if rule not in selected]
            self._refresh_rule_table()
            self.status.configure(text=f"已删除 {len(selected)} 条转换词；点击保存并热更新后生效")

    def _edit_rule_cell(self, event) -> None:
        item = self.rule_table.identify_row(event.y)
        column = self.rule_table.identify_column(event.x)
        if not item or column not in ("#1", "#2"):
            return
        source, replacement = self.rule_table.item(item, "values")
        is_source = column == "#1"
        value = simpledialog.askstring("编辑转换词", "原词 / 正则：" if is_source else "替换为：", initialvalue=source if is_source else replacement, parent=self)
        if value is None:
            return
        value = value.strip()
        if is_source and not value:
            messagebox.showwarning("原词不能为空", "原词或正则表达式不能为空。", parent=self)
            return
        updated = (value, replacement) if is_source else (source, value)
        if is_source and value != source and any(existing == value for existing, _ in self._rule_values):
            messagebox.showwarning("原词重复", f"“{value}”已有转换规则。", parent=self)
            return
        position = self._rule_values.index((source, replacement))
        self._rule_values[position] = updated
        self._refresh_rule_table()
        self.status.configure(text="转换词已修改；点击保存后热更新")

    def _build_logs(self) -> None:
        colors = self.colors
        hint = ttk.Label(
            self.logs_tab, text="实时读取 client_latest.log 与 server_latest.log；选中后可复制报错。",
            style="Hint.TLabel", justify="left",
        )
        hint.pack(anchor="w", pady=(0, 8))
        self._track_wrap(hint, 20)
        panel = RoundedPanel(
            self.logs_tab, colors=colors, fill="panel", outline="border",
            outer_bg=colors["background"], radius=RADIUS_CARD, padding=(12, 10),
        )
        panel.pack(fill="both", expand=True)
        card = panel.body
        log_container = tk.Frame(card, background=colors["panel"])
        log_container.pack(fill="both", expand=True)
        log_bg = colors.get("log_bg", colors["surface"])
        try:
            if _hex_luminance(log_bg) < 0.8:
                log_bg = colors["surface"]
        except (TypeError, ValueError):
            log_bg = colors["surface"]
        self.log_view = tk.Text(
            log_container, wrap="none", state="disabled", font=self._font(9, mono=True), background=log_bg,
            foreground=colors["text"], insertbackground=colors["mint"], selectbackground=colors["selection"],
            selectforeground=self._selected_foreground, relief="flat", borderwidth=0, highlightthickness=1,
            highlightbackground=colors["border"], highlightcolor=colors["border"],
        )
        self.log_view.tag_configure("log_error", foreground=colors["danger"])
        self.log_view.tag_configure("log_warning", foreground=colors["warning"])
        self.log_view.tag_configure("log_info", foreground=colors["mint_text"])
        self.log_view.tag_configure("log_debug", foreground=colors["subtle"])
        self.log_view.tag_configure("log_section", foreground=colors["mint"], font=self._font(9, "bold", mono=True))
        scrollbar_options = {
            "background": colors["border_strong"], "activebackground": colors["mint_hover"],
            "troughcolor": log_bg, "relief": "flat", "borderwidth": 0,
            "highlightbackground": colors["border"], "highlightcolor": colors["border"],
            "highlightthickness": 0, "elementborderwidth": 0,
        }
        vertical_scrollbar = tk.Scrollbar(log_container, orient="vertical", command=self.log_view.yview, **scrollbar_options)
        horizontal_scrollbar = tk.Scrollbar(log_container, orient="horizontal", command=self.log_view.xview, **scrollbar_options)
        self.log_view.configure(yscrollcommand=vertical_scrollbar.set, xscrollcommand=horizontal_scrollbar.set)
        self.log_view.grid(row=0, column=0, sticky="nsew")
        vertical_scrollbar.grid(row=0, column=1, sticky="ns")
        horizontal_scrollbar.grid(row=1, column=0, sticky="ew")
        log_container.rowconfigure(0, weight=1)
        log_container.columnconfigure(0, weight=1)
        controls = tk.Frame(card, background=colors["panel"])
        controls.pack(fill="x", pady=(8, 0))
        RoundedButton(
            controls, text="复制选中", command=self.copy_selected_log, colors=colors,
            variant="card", style_name="Card.TButton", outer_bg=colors["panel"],
            font=self._font(9), radius=RADIUS_CONTROL, padx=12, pady=7,
        ).pack(side="left")
        RoundedButton(
            controls, text="复制全部", command=self.copy_all_logs, colors=colors,
            variant="card", style_name="Card.TButton", outer_bg=colors["panel"],
            font=self._font(9), radius=RADIUS_CONTROL, padx=12, pady=7,
        ).pack(side="left", padx=6)
        RoundedButton(
            controls, text="立即刷新", command=lambda: self.refresh_logs(force=True), colors=colors,
            variant="accent", style_name="Accent.TButton", outer_bg=colors["panel"],
            font=self._font(10, "bold"), radius=RADIUS_CONTROL, padx=14, pady=8,
        ).pack(side="right")

    def _start_tray(self) -> None:
        """管理器关闭窗口后仍驻留系统托盘，退出动作必须由菜单明确触发。"""
        try:
            import pystray
            from core.app_icon import load_tray_image
        except ImportError:
            self.status.configure(text="未安装托盘依赖；请使用“退出并停止输入”关闭。")
            return
        image = load_tray_image()
        if image is None:
            self.status.configure(text="未找到应用图标或托盘依赖；请使用“退出并停止输入”关闭。")
            return
        menu = pystray.Menu(
            pystray.MenuItem("打开 CapsWriter 管理器", lambda icon, item: self._tray_commands.put("show"), default=True),
            pystray.MenuItem("重启输入引擎", lambda icon, item: self._tray_commands.put("restart")),
            pystray.MenuItem("退出并停止输入", lambda icon, item: self._tray_commands.put("shutdown")),
        )
        self._tray_icon = pystray.Icon("capswriter_manager", image, "CapsWriter 本地输入管理器", menu)
        import threading
        threading.Thread(target=self._tray_icon.run, name="capswriter-manager-tray", daemon=True).start()

    def _process_tray_commands(self) -> None:
        try:
            while True:
                command = self._tray_commands.get_nowait()
                if command == "show":
                    self.show_window()
                elif command == "restart":
                    self.restart_engine()
                elif command == "shutdown":
                    self.shutdown()
                    return
                elif command == "engine_failed":
                    self.status.configure(text="识别引擎启动失败，请打开运行日志查看错误")
                elif command == "engine_timeout":
                    self.status.configure(text="识别模型启动超时，请打开运行日志查看错误")
                elif command == "engine_ready":
                    self.status.configure(text="引擎已就绪")
        except queue.Empty:
            pass
        if self.winfo_exists():
            self.after(150, self._process_tray_commands)

    def hide_window(self) -> None:
        self.withdraw()
        self.status.configure(text="管理器已隐藏，输入引擎仍在运行")

    def show_window(self) -> None:
        self.deiconify()
        self.state("normal")
        self.lift()
        self.focus_force()

    def _read_log_tail(self, path: Path, max_chars: int = 22000) -> str:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            return text[-max_chars:]
        except OSError as exc:
            return f"无法读取 {path.name}: {exc}"

    def _ensure_input_notice_state(self) -> dict[str, Any]:
        """延迟补齐输入提示状态，兼容旧测试和轻量 Mock 管理器。"""
        state = self.__dict__
        state.setdefault("_input_notice_initialized", False)
        state.setdefault("_input_notice_seen", [])
        state.setdefault("_input_notice_seen_set", set())
        state.setdefault("_input_notice_active", False)
        state.setdefault("_input_notice_device_key", None)
        state.setdefault("_input_notice_last_notified", None)
        state.setdefault("_input_device", None)
        state.setdefault("_input_device_key", _INPUT_NOTICE_UNSET)
        return state

    def _set_microphone_status(self, text: str, style: str) -> None:
        """更新顶部设备状态条；界面销毁时不影响后台刷新。"""
        try:
            self.mic_status.configure(text=text, style=style)
        except Exception:
            pass

    def _remember_input_marker(self, state: dict[str, Any], line: str) -> None:
        seen = state["_input_notice_seen"]
        seen_set = state["_input_notice_seen_set"]
        seen.append(line)
        seen_set.add(line)
        while len(seen) > 200:
            seen_set.discard(seen.pop(0))

    def _process_input_log(self, client_log: str) -> None:
        """利用现有日志刷新识别新产出的静音标记，首轮仅建立基线。"""
        state = self._ensure_input_notice_state()
        markers = input_log_markers(client_log)
        if not state["_input_notice_initialized"]:
            for line, _kind in markers:
                self._remember_input_marker(state, line)
            state["_input_notice_initialized"] = True
            return
        seen_set = state["_input_notice_seen_set"]
        for line, kind in markers:
            if line in seen_set:
                continue
            self._remember_input_marker(state, line)
            if kind == "silent":
                self._handle_input_silent()
            else:
                self._handle_input_signal()

    def _query_input_device(self) -> dict[str, Any] | None:
        try:
            device = preferred_input_device()
        except Exception:
            return None
        if not isinstance(device, dict) or not device:
            return None
        if int(device.get("max_input_channels", 1)) < 1:
            return None
        return dict(device)

    def _resolve_notice_input_device(self, state: dict[str, Any]) -> dict[str, Any] | None:
        device = state.get("_input_device")
        if isinstance(device, dict) and device:
            return device
        device = self._query_input_device()
        if device is not None:
            state["_input_device"] = device
            state["_input_device_key"] = input_device_identity(device)
        return device

    def _handle_input_silent(self) -> None:
        """静音标记：顶部状态显示醒目提示，并按 30 秒限频发托盘通知。"""
        state = self._ensure_input_notice_state()
        if not getattr(self, "input_enabled", True):
            return
        device = self._resolve_notice_input_device(state)
        notice = input_silent_notice_text(device)
        state["_input_notice_active"] = True
        state["_input_notice_device_key"] = input_device_identity(device)
        self._set_microphone_status(notice, "MicOffline.TLabel")
        self._notify_input_silent(notice)

    def _handle_input_signal(self) -> None:
        """正常信号：自动清除静音提示并恢复当前设备状态。"""
        state = self._ensure_input_notice_state()
        state["_input_notice_active"] = False
        state["_input_notice_device_key"] = None
        if not getattr(self, "input_enabled", True):
            self._set_microphone_status("收音：已临时关闭", "MicOffline.TLabel")
            return
        device = state.get("_input_device")
        if not isinstance(device, dict) or not device:
            device = self._resolve_notice_input_device(state)
        if device:
            self._set_microphone_status(microphone_status_text(device), "MicOnline.TLabel")
        else:
            self._set_microphone_status("麦克风：未连接（持续检查中）", "MicOffline.TLabel")

    def _notify_input_silent(self, message: str) -> None:
        """使用 pystray 气泡提示，不弹窗、不抢焦点；30 秒内最多一次。"""
        state = self._ensure_input_notice_state()
        icon = self.__dict__.get("_tray_icon")
        notify = getattr(icon, "notify", None)
        if not callable(notify):
            return
        now = time.monotonic()
        last = state.get("_input_notice_last_notified")
        if last is not None and now - last < _INPUT_NOTICE_COOLDOWN_SECONDS:
            return
        state["_input_notice_last_notified"] = now
        try:
            notify(message, "CapsWriter 麦克风提示")
        except Exception:
            pass

    def _clear_input_notice(self, *, reset_device: bool = False) -> None:
        state = self._ensure_input_notice_state()
        state["_input_notice_active"] = False
        state["_input_notice_device_key"] = None
        if reset_device:
            state["_input_device"] = None
            state["_input_device_key"] = None

    def _apply_input_device_status(self, device: dict[str, Any] | None) -> None:
        """设备切换或断开时清除旧静音提示，否则按当前状态渲染。"""
        state = self._ensure_input_notice_state()
        new_key = input_device_identity(device)
        previous_key = state.get("_input_device_key", _INPUT_NOTICE_UNSET)
        if (previous_key is not _INPUT_NOTICE_UNSET and previous_key != new_key) or device is None:
            state["_input_notice_active"] = False
            state["_input_notice_device_key"] = None
        state["_input_device"] = device
        state["_input_device_key"] = new_key
        if device is None:
            self._set_microphone_status("麦克风：未连接（持续检查中）", "MicOffline.TLabel")
        elif state["_input_notice_active"]:
            self._set_microphone_status(input_silent_notice_text(device), "MicOffline.TLabel")
        else:
            self._set_microphone_status(microphone_status_text(device), "MicOnline.TLabel")

    def refresh_microphone_status(self) -> None:
        """独立显示默认输入设备；与客户端的 5 秒热插拔恢复相互独立。"""
        if not self.input_enabled:
            self._clear_input_notice(reset_device=True)
            self._set_microphone_status("收音：已临时关闭", "MicOffline.TLabel")
            if self.winfo_exists():
                self.after(2000, self.refresh_microphone_status)
            return
        device = self._query_input_device()
        self._apply_input_device_status(device)
        if self.winfo_exists():
            self.after(2000, self.refresh_microphone_status)

    def _schedule_log_refresh(self, delay_ms: int = 1000) -> None:
        """保持唯一的日志轮询任务，避免手动刷新叠加定时器。"""
        if self._log_refresh_after_id is not None:
            return
        try:
            if self.winfo_exists():
                self._log_refresh_after_id = self.after(delay_ms, self._run_scheduled_log_refresh)
        except tk.TclError:
            self._log_refresh_after_id = None

    def _run_scheduled_log_refresh(self) -> None:
        """执行一次刷新；单次异常不能打断后续轮询。"""
        self._log_refresh_after_id = None
        try:
            self.refresh_logs()
        except Exception as exc:
            try:
                self.status.configure(text=f"日志刷新失败，正在自动重试：{exc}")
            except tk.TclError:
                pass
        finally:
            self._schedule_log_refresh()

    def _log_selection_active(self) -> bool:
        """只在用户仍聚焦日志选区时暂停自动重绘。"""
        return bool(self.log_view.tag_ranges("sel")) and self.focus_get() == self.log_view

    def refresh_logs(self, force: bool = False) -> None:
        """读取并重绘日志；手动刷新可越过当前文本选区。"""
        client_log = self._read_log_tail(ROOT_DIR / "logs" / "client_latest.log")
        server_log = self._read_log_tail(ROOT_DIR / "logs" / "server_latest.log")
        content = "\n\n===== 客户端日志 =====\n" + client_log
        content += "\n\n===== 服务端日志 =====\n" + server_log
        content += "\n\n===== 麦克风重连事件（客户端） =====\n" + reconnect_log_excerpt(client_log)
        if content == self._last_log_text or (not force and self._log_selection_active()):
            return
        follow_tail = not self._last_log_text or self.log_view.yview()[1] >= 0.995
        self.log_view.configure(state="normal")
        try:
            self.log_view.delete("1.0", "end")
            for line in content.splitlines(keepends=True):
                tag = log_line_tag(line)
                self.log_view.insert("end", line, tag) if tag else self.log_view.insert("end", line)
            if follow_tail:
                self.log_view.see("end")
        finally:
            self.log_view.configure(state="disabled")
        # 只有完整重绘成功后才提交快照；失败时下一轮必须重试同一内容。
        self._last_log_text = content
        self._process_input_log(client_log)

    def copy_selected_log(self) -> None:
        try:
            text = self.log_view.get("sel.first", "sel.last")
        except tk.TclError:
            messagebox.showinfo("复制日志", "请先在日志页选中要复制的内容。")
            return
        self.clipboard_clear(); self.clipboard_append(text)
        self.status.configure(text="已复制选中的日志")

    def copy_all_logs(self) -> None:
        self.clipboard_clear(); self.clipboard_append(self._last_log_text)
        self.status.configure(text="已复制当前日志")

    def reload_shortcuts(self) -> None:
        self.shortcut_table.delete(*self.shortcut_table.get_children())
        self.shortcut_table._cw_hover_item = None
        for index, shortcut in enumerate(load_settings()["shortcuts"], start=1):
            self.shortcut_table.insert(
                "", "end",
                values=(
                    shortcut["key"], shortcut.get("type", "keyboard"),
                    "长按" if shortcut.get("hold_mode", True) else "单击",
                    "是" if shortcut.get("suppress", False) else "否",
                    "是" if shortcut.get("enabled", True) else "否",
                ),
                tags=self._row_tags(index),
            )

    def add_shortcut(self) -> None:
        key = self.key_entry.get().strip().lower()
        if not key:
            return
        kind = self.type_var.get()
        if kind == "mouse" and key not in {"x1", "x2"}:
            messagebox.showerror("快捷键无效", "鼠标快捷键当前支持 x1 或 x2。")
            return
        index = len(self.shortcut_table.get_children()) + 1
        self.shortcut_table.insert("", "end", values=(key, kind, "长按", "是", "是"), tags=self._row_tags(index))
        self.key_entry.delete(0, "end")
        self.status.configure(text=f"快捷键已加入：{key}；点击保存并立即生效")

    def delete_shortcut(self) -> None:
        deleted = 0
        for item in self.shortcut_table.selection():
            self.shortcut_table.delete(item)
            deleted += 1
        if deleted:
            self.status.configure(text=f"已删除 {deleted} 条快捷键；点击保存并立即生效")

    def save_shortcuts(self) -> None:
        shortcuts = []
        seen = set()
        for item in self.shortcut_table.get_children():
            key, kind, hold, suppress, enabled = self.shortcut_table.item(item, "values")
            if key in seen:
                messagebox.showerror("快捷键重复", f"{key} 已存在。")
                return
            seen.add(key)
            shortcuts.append({"key": key, "type": kind, "hold_mode": hold == "长按", "suppress": suppress == "是", "enabled": enabled == "是"})
        save_settings({"shortcuts": shortcuts})
        self.status.configure(text="快捷键已保存并热更新")

    def reload_hotwords(self) -> None:
        self._word_values["client"] = read_lines(HOT_FILE)
        self._invalidate_word_undo("已重新载入常用词，旧的快加撤销记录已清空。")
        self._refresh_word_table("client")
        self._refresh_word_counts()

    def save_hotwords(self) -> None:
        from cw_ui import HOTWORD_FILE_HEADER

        write_lines(HOT_FILE, self._word_values["client"], HOTWORD_FILE_HEADER)
        self._refresh_word_counts()
        self._refresh_word_table("client")
        self._set_quick_feedback("常用词已保存并立即热更新。", "success")
        self.status.configure(text="热词已保存并热更新")

    def reload_server_hotwords(self) -> None:
        self._word_values["server"] = read_lines(SERVER_HOT_FILE)
        self._refresh_word_table("server")
        self._refresh_word_counts()

    def save_server_hotwords(self) -> None:
        write_lines(SERVER_HOT_FILE, self._word_values["server"], "# 由 CapsWriter 管理器维护的服务端识别热词，每行一个")
        self._refresh_word_counts()
        if not server_hotword_supported(ServerConfig.model_type):
            self.status.configure(text=f"服务端热词已保存；当前 {ServerConfig.model_type} 引擎不会读取它")
            return
        self.status.configure(text="服务端热词已保存，正在重启识别引擎以载入新词库…")
        self.restart_engine()

    def extract_candidates(self) -> None:
        text = self.article_text.get("1.0", "end")
        tokens = re.findall(r"[A-Za-z][A-Za-z0-9_+.-]{2,}|[\u4e00-\u9fff]{2,8}", text)
        counts: dict[str, int] = {}
        for token in tokens:
            counts[token] = counts.get(token, 0) + 1
        known = set(self._word_values["client"])
        choices = sorted((token for token, count in counts.items() if count == 1 and token not in known), key=lambda x: (-len(x), x))[:200]
        self.candidates.delete(0, "end")
        for token in choices:
            self.candidates.insert("end", token)

    def add_candidates(self) -> None:
        from cw_ui import (
            HOTWORD_FILE_HEADER,
            append_hotword_entries,
            parse_hotword_entries,
            split_new_hotword_entries,
        )

        selected = [self.candidates.get(i) for i in self.candidates.curselection()]
        if not selected:
            return
        raw_doc = self._read_hotword_document(HOT_FILE)
        if raw_doc is None:
            self._set_quick_feedback("读取热词失败，未加入候选", "error")
            self.status.configure(text="加入候选失败，请检查热词文件权限")
            return
        disk_entries = parse_hotword_entries(raw_doc)
        added, _ = split_new_hotword_entries(selected, disk_entries or self._word_values["client"])
        if not added:
            self._set_quick_feedback("选中的候选词已在常用词中", "hint")
            return
        updated_doc = append_hotword_entries(raw_doc, added, HOTWORD_FILE_HEADER)
        try:
            self._write_hotword_document(HOT_FILE, updated_doc)
        except OSError as exc:
            self._set_quick_feedback(f"保存失败，未写入：{exc}", "error")
            self.status.configure(text="加入候选失败，请检查热词文件权限")
            return
        new_values = parse_hotword_entries(updated_doc)
        self._word_values["client"] = new_values
        self._word_undo_stack.append({"kind": "add", "entries": list(added)})
        self._clear_word_search_for_reveal("client")
        self._refresh_word_table("client")
        self._refresh_word_counts()
        self._refresh_undo_button()
        start = len(new_values) - len(added)
        self._select_word_positions("client", range(start, len(new_values)))
        self._set_quick_feedback(f"已保存 {len(added)} 条候选词", "success")
        self.status.configure(text=f"已加入 {len(added)} 条候选词并自动保存")

    def reload_mappings(self) -> None:
        self._rule_preserved, self._rule_values = read_rule_rows(RULE_FILE)
        self._refresh_rule_table()

    def save_mappings(self) -> None:
        write_rule_rows(RULE_FILE, self._rule_preserved, self._rule_values)
        self.status.configure(text="转换词已保存并热更新")

    def _ensure_lifecycle_state(self) -> None:
        """延迟初始化生命周期状态，避免触碰并行维护的界面初始化代码。"""
        import threading
        state = self.__dict__
        if "_lifecycle_lock" not in state:
            self._lifecycle_lock = threading.RLock()
        if "_lifecycle_op_lock" not in state:
            self._lifecycle_op_lock = threading.Lock()
        if "_lifecycle_events" not in state:
            self._lifecycle_events = queue.Queue()
        if "_lifecycle_pump_after_id" not in state:
            self._lifecycle_pump_after_id = None
        if "_shutting_down" not in state:
            self._shutting_down = False
        if "_waiter_cancel" not in state:
            self._waiter_cancel = None

    def _set_engine_status(self, text: str) -> None:
        if text == "本地输入引擎已就绪（麦克风每 5 秒自动重连检查）":
            text = "引擎已就绪"
        try:
            self.status.configure(text=text)
        except tk.TclError:
            pass

    def _schedule_lifecycle_pump(self, delay_ms: int = 50) -> None:
        if getattr(self, "_shutting_down", False):
            return
        if getattr(self, "_lifecycle_pump_after_id", None) is not None:
            return
        try:
            if self.winfo_exists():
                self._lifecycle_pump_after_id = self.after(delay_ms, self._drain_lifecycle_events)
        except tk.TclError:
            self._lifecycle_pump_after_id = None

    def _drain_lifecycle_events(self) -> None:
        """唯一主线程事件泵：按 generation 丢弃过期回调。"""
        self._lifecycle_pump_after_id = None
        if self._shutting_down:
            return
        try:
            while True:
                generation, event, payload = self._lifecycle_events.get_nowait()
                self._handle_lifecycle_event(generation, event, payload)
                if self._shutting_down:
                    return
        except queue.Empty:
            pass
        self._schedule_lifecycle_pump()

    def _begin_waiter_locked(self):
        import threading
        if self._waiter_cancel is not None:
            self._waiter_cancel.set()
        cancel = threading.Event()
        self._waiter_cancel = cancel
        return cancel

    def _cancel_waiter_locked(self) -> None:
        if self._waiter_cancel is not None:
            self._waiter_cancel.set()
            self._waiter_cancel = None

    def _worker_is_current(self, generation: int, cancel=None) -> bool:
        with self._lifecycle_lock:
            if self._shutting_down or generation != self._engine_generation:
                return False
            if cancel is not None:
                if cancel is not self._waiter_cancel or cancel.is_set():
                    return False
            return True

    def _post_lifecycle_event(self, generation: int, event: str, payload=None, cancel=None) -> bool:
        with self._lifecycle_lock:
            if self._shutting_down or generation != self._engine_generation:
                return False
            if cancel is not None and cancel is not self._waiter_cancel:
                return False
            self._lifecycle_events.put((generation, event, payload))
            return True

    def _handle_lifecycle_event(self, generation: int, event: str, payload=None) -> None:
        if self._shutting_down or generation != self._engine_generation:
            return
        if event == "server_ready":
            if not self.input_enabled:
                return
            if payload == "reused":
                self._set_engine_status("检测到已运行的本地识别服务，正在复用…")
            self._start_client(generation)
        elif event == "engine_status":
            if payload:
                self._set_engine_status(str(payload))
        elif event == "engine_failed":
            detail = f"：{payload}" if payload else ""
            self._set_engine_status(f"识别引擎启动失败{detail}，请打开运行日志查看错误")
        elif event == "engine_timeout":
            self._set_engine_status("识别模型启动超时，请打开运行日志查看错误")
        elif event == "engine_blocked":
            self._set_engine_status(str(payload or "识别引擎无法启动"))

    def _detach_owned_processes_locked(self) -> list[subprocess.Popen]:
        unique: dict[int, subprocess.Popen] = {}
        for process in [*self.children_processes, self._server_process, self._client_process]:
            if process is not None and id(process) not in unique:
                unique[id(process)] = process
        self.children_processes.clear()
        self._server_process = None
        self._client_process = None
        return list(unique.values())

    def start_engine(self) -> None:
        self._ensure_lifecycle_state()
        import threading
        with self._lifecycle_lock:
            self._shutting_down = False
            self._engine_generation += 1
            generation = self._engine_generation
            cancel = self._begin_waiter_locked()
        self._schedule_lifecycle_pump()
        self._set_engine_status("正在准备本地识别模型；首次缺失时会自动下载，请在运行日志查看进度…")
        threading.Thread(
            target=self._start_engine_worker,
            args=(generation, cancel),
            name="capswriter-engine-start",
            daemon=True,
        ).start()

    def _start_engine_worker(self, generation: int, cancel) -> None:
        with self._lifecycle_op_lock:
            if not self._worker_is_current(generation, cancel):
                return
            self._launch_engine_locked(generation, cancel)

    def _launch_engine_locked(self, generation: int, cancel) -> None:
        from core.process_lifecycle import inspect_listening_service, spawn_managed_process
        if not self._worker_is_current(generation, cancel):
            return
        kind, process, message = inspect_listening_service(
            int(ServerConfig.port), ROOT_DIR, "server",
        )
        if kind == "ours":
            with self._lifecycle_lock:
                if not self._worker_is_current(generation, cancel):
                    return
                self._server_process = None
            self._post_lifecycle_event(generation, "server_ready", "reused", cancel)
            return
        if kind == "unknown":
            # 缺少检查组件时，只有端口确实无人监听才允许启动，避免抢占外部服务。
            if not local_server_is_available(timeout=0.2):
                kind = "none"
            elif "已拒绝" not in message:
                message = f"{message}，已拒绝启动"
        if kind != "none":
            self._post_lifecycle_event(generation, "engine_blocked", message, cancel)
            return
        if not self._worker_is_current(generation, cancel):
            return
        try:
            server_process = spawn_managed_process(
                [*runtime_command("start_server.py"), "--managed"], ROOT_DIR,
            )
        except OSError as exc:
            self._post_lifecycle_event(generation, "engine_failed", str(exc), cancel)
            return
        with self._lifecycle_lock:
            current = self._worker_is_current(generation, cancel)
            if current:
                self._server_process = server_process
                self.children_processes.append(server_process)
        if not current:
            stop_managed_process_tree(server_process)
            return
        self._post_lifecycle_event(
            generation,
            "engine_status",
            "正在准备本地识别模型；首次缺失时会自动下载，请在运行日志查看进度…",
            cancel,
        )
        self._start_client_when_server_ready(generation, server_process, cancel)

    def _start_client_when_server_ready(
        self,
        generation: int,
        server_process: subprocess.Popen,
        cancel=None,
    ) -> None:
        """等待服务端端口就绪并投递带 generation 的就绪事件；取消时立即唤醒。"""
        import socket
        import threading
        self._ensure_lifecycle_state()
        if cancel is None:
            with self._lifecycle_lock:
                if self._waiter_cancel is None:
                    self._waiter_cancel = threading.Event()
                cancel = self._waiter_cancel
        deadline = time.monotonic() + ServerConfig.engine_start_timeout
        while True:
            if not self._worker_is_current(generation, cancel):
                return
            try:
                exited = server_process.poll() is not None
            except Exception:
                exited = True
            if exited:
                self._post_lifecycle_event(generation, "engine_failed", None, cancel)
                return
            try:
                with socket.create_connection(("127.0.0.1", int(ServerConfig.port)), timeout=0.3):
                    self._post_lifecycle_event(generation, "server_ready", None, cancel)
                    return
            except OSError:
                pass
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._post_lifecycle_event(generation, "engine_timeout", None, cancel)
                return
            cancel.wait(min(0.25, remaining))

    def _start_client(self, generation: int | None = None) -> None:
        """只启动本机收音客户端；服务端和管理器保持运行。"""
        self._ensure_lifecycle_state()
        from core.process_lifecycle import spawn_managed_process
        old = None
        with self._lifecycle_lock:
            if self._shutting_down or not self.input_enabled:
                return
            if generation is not None and generation != self._engine_generation:
                return
            if self._client_process is not None:
                try:
                    still_running = self._client_process.poll() is None
                except Exception:
                    still_running = False
                if still_running:
                    return
                old = self._client_process
                self._client_process = None
                self.children_processes = [
                    child for child in self.children_processes if child is not old
                ]
            try:
                client_process = spawn_managed_process(
                    [*runtime_command("start_client.py"), "--managed"], ROOT_DIR,
                )
            except OSError as exc:
                self._set_engine_status(f"识别引擎启动失败：{exc}")
                return
            self._client_process = client_process
            self.children_processes.append(client_process)
        if old is not None:
            stop_managed_process_tree(old)
        self._set_engine_status("本地输入引擎已就绪（麦克风每 5 秒自动重连检查）")

    def _stop_client(self) -> None:
        """停止麦克风客户端，不重启管理器或本地识别服务端。"""
        self._ensure_lifecycle_state()
        with self._lifecycle_lock:
            process = self._client_process
            self._client_process = None
            if process is not None:
                self.children_processes = [
                    child for child in self.children_processes if child is not process
                ]
        if process is not None:
            stop_managed_process_tree(process)

    def _refresh_input_toggle(self) -> None:
        if self.input_enabled:
            self.input_toggle_button.configure(text="收音中", style="InputEnabled.TButton")
        else:
            self.input_toggle_button.configure(text="收音已关", style="InputPaused.TButton")

    def toggle_input(self) -> None:
        """临时停/开本机麦克风，避免远程桌面双端重复输入。"""
        self._ensure_lifecycle_state()
        self.input_enabled = not self.input_enabled
        self._refresh_input_toggle()
        if not self.input_enabled:
            with self._lifecycle_lock:
                self._cancel_waiter_locked()
            self._stop_client()
            self._clear_input_notice(reset_device=True)
            self.mic_status.configure(text="收音：已临时关闭", style="MicOffline.TLabel")
            self._set_engine_status("本机收音已临时关闭；识别服务和管理器仍在运行")
            return
        server = self._server_process
        try:
            server_running = bool(server and server.poll() is None)
        except Exception:
            server_running = False
        if server_running:
            import threading
            with self._lifecycle_lock:
                if self._shutting_down:
                    return
                generation = self._engine_generation
                cancel = self._begin_waiter_locked()
            self._set_engine_status("正在重新开启本机收音…")
            threading.Thread(
                target=self._start_client_when_server_ready,
                args=(generation, server, cancel),
                name="capswriter-input-resume",
                daemon=True,
            ).start()
        else:
            self._set_engine_status("识别服务未运行，正在恢复输入引擎…")
            self.start_engine()

    def _restart_engine_worker(self, generation: int, cancel) -> None:
        with self._lifecycle_op_lock:
            if not self._worker_is_current(generation, cancel):
                return
            try:
                stopped, message = force_stop_local_capswriter_server(wait_ms=3000)
            except Exception as exc:
                self._post_lifecycle_event(
                    generation, "engine_blocked", f"重启识别引擎失败：{exc}", cancel,
                )
                return
            if not stopped:
                self._post_lifecycle_event(generation, "engine_blocked", message, cancel)
                return
            if not self._worker_is_current(generation, cancel):
                return
            self._post_lifecycle_event(
                generation, "engine_status", "正在启动干净的本地识别服务…", cancel,
            )
            self._launch_engine_locked(generation, cancel)

    def _stop_listening_capswriter_server(self) -> None:
        """退出兜底：只结束已校验身份且监听当前服务端口的残留进程。"""
        from core.process_lifecycle import inspect_listening_service, terminate_verified_process_tree
        kind, process, _ = inspect_listening_service(
            int(ServerConfig.port), ROOT_DIR, "server",
        )
        if kind == "ours" and process is not None:
            terminate_verified_process_tree(process)

    def _remove_instance_record(self) -> None:
        from core.process_lifecycle import current_process_create_time, remove_instance_record_if_owned
        try:
            remove_instance_record_if_owned(
                INSTANCE_FILE, os.getpid(), current_process_create_time(),
            )
        except Exception:
            pass

    def restart_engine(self) -> None:
        """立即反馈后异步重启；旧进程树经 Job 清理，端口兜底只认已校验归属。"""
        self._ensure_lifecycle_state()
        import threading
        self._set_engine_status("正在重启识别引擎…")
        try:
            self.update_idletasks()
        except tk.TclError:
            pass
        with self._lifecycle_lock:
            self._shutting_down = False
            self._engine_generation += 1
            generation = self._engine_generation
            cancel = self._begin_waiter_locked()
            processes = self._detach_owned_processes_locked()
        self._schedule_lifecycle_pump()
        for process in processes:
            stop_managed_process_tree(process)
        threading.Thread(
            target=self._restart_engine_worker,
            args=(generation, cancel),
            name="capswriter-engine-restart",
            daemon=True,
        ).start()

    def stop_engine(self) -> None:
        self._ensure_lifecycle_state()
        with self._lifecycle_lock:
            self._engine_generation += 1
            self._cancel_waiter_locked()
            processes = self._detach_owned_processes_locked()
        for process in processes:
            stop_managed_process_tree(process)

    def shutdown(self) -> None:
        self._ensure_lifecycle_state()
        self._set_engine_status("正在退出并停止输入…")
        try:
            self.update_idletasks()
        except tk.TclError:
            pass
        with self._lifecycle_lock:
            self._shutting_down = True
            self._engine_generation += 1
            self._cancel_waiter_locked()
            processes = self._detach_owned_processes_locked()
        if self._log_refresh_after_id is not None:
            try:
                self.after_cancel(self._log_refresh_after_id)
            except tk.TclError:
                pass
            self._log_refresh_after_id = None
        pump_id = getattr(self, "_lifecycle_pump_after_id", None)
        if pump_id is not None:
            try:
                self.after_cancel(pump_id)
            except tk.TclError:
                pass
            self._lifecycle_pump_after_id = None
        for process in processes:
            stop_managed_process_tree(process)
        try:
            self._stop_listening_capswriter_server()
        except Exception:
            pass
        if self._tray_icon:
            try:
                self._tray_icon.stop()
            except Exception:
                pass
            self._tray_icon = None
        self._remove_instance_record()
        try:
            self.destroy()
        except tk.TclError:
            pass


def main() -> None:
    from core.app_icon import set_app_user_model_id
    set_app_user_model_id()
    parser = argparse.ArgumentParser()
    parser.add_argument("--restart", action="store_true")
    parser.add_argument("--enable-startup", action="store_true")
    parser.add_argument("--disable-startup", action="store_true")
    parser.add_argument("--stop", action="store_true")
    parser.add_argument("--self-test", type=Path)
    args = parser.parse_args()
    if args.self_test:
        if not run_frozen_runtime_self_test(args.self_test):
            raise SystemExit(1)
        return
    if args.stop:
        stop_previous_manager()
    if args.enable_startup:
        set_startup_enabled(True)
    if args.disable_startup:
        set_startup_enabled(False)
    if args.enable_startup or args.disable_startup or args.stop:
        return
    if args.restart:
        stop_previous_manager()
    guard = InstanceGuard()
    if not guard.acquire():
        messagebox.showinfo("CapsWriter", "管理器已在运行；为避免重复录音监听，本次启动已取消。")
        return
    from core.process_lifecycle import current_process_create_time, write_instance_record
    write_instance_record(INSTANCE_FILE, os.getpid(), current_process_create_time())
    try:
        CapsWriterManager().mainloop()
    finally:
        guard.release()


if __name__ == "__main__":
    main()
