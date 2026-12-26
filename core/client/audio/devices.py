# coding: utf-8
"""Windows 会话切换下的音频输入设备选择。"""

from __future__ import annotations

import ctypes
import os
import threading
import logging
from ctypes import wintypes
from typing import Any

import sounddevice as sd


_PORTAUDIO_LOCK = threading.RLock()
_REMOTE_MARKERS = ("远程音频", "remote audio", "remoteaudio", "rdp audio")
_PREFERRED_MIC_MARKERS = ("麦克风", "microphone", "mic input", " mic ")
_UNSUITABLE_INPUT_MARKERS = (
    "立体声混音",
    "stereo mix",
    "what u hear",
    "wave out mix",
    "loopback",
    "monitor of",
    "线路输入",
    "line input",
    "声音映射器",
    "sound mapper",
    "主声音捕获驱动程序",
    "primary sound capture",
)


def is_remote_session() -> bool:
    """返回当前进程所在 Windows 会话是否通过远程桌面连接。"""
    if os.name != "nt":
        return os.environ.get("SESSIONNAME", "").upper().startswith("RDP-")

    buffer = ctypes.c_void_p()
    byte_count = wintypes.DWORD()
    session_id = wintypes.DWORD()
    try:
        if not ctypes.windll.kernel32.ProcessIdToSessionId(os.getpid(), ctypes.byref(session_id)):
            raise ctypes.WinError()
        # WTSClientProtocolType: 0 表示本机控制台，2 表示 RDP。
        if not ctypes.windll.wtsapi32.WTSQuerySessionInformationW(
            None,
            session_id.value,
            16,
            ctypes.byref(buffer),
            ctypes.byref(byte_count),
        ):
            raise ctypes.WinError()
        protocol = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ushort)).contents.value
        return protocol == 2
    except Exception:
        return os.environ.get("SESSIONNAME", "").upper().startswith("RDP-")
    finally:
        if buffer.value:
            ctypes.windll.wtsapi32.WTSFreeMemory(buffer)


def is_remote_input(device: dict[str, Any]) -> bool:
    name = str(device.get("name", "")).casefold()
    return any(marker in name for marker in _REMOTE_MARKERS)


def is_unsuitable_input(device: dict[str, Any]) -> bool:
    """返回设备是否不适合麦克风听写。

    立体声混音和系统映射器会在物理麦克风断开后仍然成功打开，
    却只生成近似静音的“假健康”音频流。
    """
    name = str(device.get("name", "")).casefold()
    return any(marker in name for marker in _UNSUITABLE_INPUT_MARKERS)


def refresh_portaudio_devices() -> None:
    """重新初始化 PortAudio，清掉远程桌面切换前缓存的设备清单。"""
    terminate = getattr(sd, "_terminate", None)
    initialize = getattr(sd, "_initialize", None)
    if not callable(terminate) or not callable(initialize):
        return
    with _PORTAUDIO_LOCK:
        terminate()
        initialize()


def windows_default_input() -> tuple[str, str]:
    """实时读取 Windows 默认录音设备（eConsole），不使用通讯默认设备或 PA 缓存。"""
    import comtypes
    from pycaw.utils import AudioUtilities
    from pycaw.api.mmdeviceapi import PROPERTYKEY

    comtypes.CoInitialize()
    try:
        endpoint = AudioUtilities.GetDeviceEnumerator().GetDefaultAudioEndpoint(1, 0)
        # 仅读取设备名称，避免遍历与选设备无关的驱动属性。
        key = PROPERTYKEY()
        key.fmtid = comtypes.GUID("{a45c254e-df1c-4efd-8020-67d146a850e0}")
        key.pid = 14
        value = endpoint.OpenPropertyStore(0).GetValue(key)
        try:
            return endpoint.GetId(), str(value.GetValue())
        finally:
            value.clear()
    finally:
        comtypes.CoUninitialize()


def _input_candidates() -> list[dict[str, Any]]:
    if os.name == "nt":
        try:
            endpoint_id, name = windows_default_input()
            hostapis = sd.query_hostapis()
            # WASAPI 保留完整端点名；MME 可能截断名称，且默认值可能是旧快照。
            matches = [
                dict(device, endpoint_id=endpoint_id)
                for device in sd.query_devices()
                if device.get("max_input_channels", 0) > 0
                and hostapis[device["hostapi"]]["name"] == "Windows WASAPI"
                and device["name"] == name
            ]
            if len(matches) == 1:
                return matches
            logging.getLogger(__name__).warning(
                "系统默认麦克风无法唯一映射，等待设备刷新，不切换其他麦克风: %s (%s), matches=%s",
                name, endpoint_id, len(matches),
            )
        except Exception as exc:
            logging.getLogger(__name__).warning("读取系统默认麦克风失败，等待恢复: %s", exc)
        return []

    # 非 Windows 平台同样只使用系统默认输入，不按枚举顺序猜测。
    try:
        device = dict(sd.query_devices(kind="input"))
        return [device] if device.get("max_input_channels", 0) > 0 else []
    except (sd.PortAudioError, ValueError):
        return []


def input_candidates(*, refresh: bool = False, refresh_if_empty: bool = True) -> list[dict[str, Any]]:
    """只返回系统当前默认输入；不可用时等待，不回退到其他麦克风。"""
    with _PORTAUDIO_LOCK:
        if refresh:
            refresh_portaudio_devices()
        candidates = _input_candidates()
        if not candidates and refresh_if_empty and not refresh:
            refresh_portaudio_devices()
            candidates = _input_candidates()
        return candidates


def preferred_input_device(*, refresh: bool = False) -> dict[str, Any] | None:
    candidates = input_candidates(refresh=refresh, refresh_if_empty=refresh)
    return candidates[0] if candidates else None
