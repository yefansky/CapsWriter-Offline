# coding: utf-8
"""本地管理器与运行中的客户端共用的轻量配置存储。"""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any


if getattr(sys, "frozen", False):
    # 单文件冻结时 __file__ 位于临时 _MEIPASS，配置和源码应读写 exe 所在目录。
    ROOT_DIR = Path(sys.executable).resolve().parent
else:
    ROOT_DIR = Path(__file__).resolve().parents[1]
SETTINGS_PATH = ROOT_DIR / "capswriter-settings.json"

DEFAULT_SETTINGS: dict[str, Any] = {
    "shortcuts": [
        {"key": "caps_lock", "type": "keyboard", "suppress": True, "hold_mode": True, "enabled": True},
        {"key": "x2", "type": "mouse", "suppress": True, "hold_mode": True, "enabled": True},
    ],
    "remove_fillers": True,
    "text_polish": False,
}


def _read_saved_settings() -> dict[str, Any]:
    """读取原始配置对象；不存在、损坏或非对象时返回空映射。"""
    try:
        saved = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError):
        return {}
    return saved if isinstance(saved, dict) else {}


def load_settings() -> dict[str, Any]:
    """返回有效配置；损坏或不存在的文件不影响语音输入启动。"""
    saved = _read_saved_settings()
    result = deepcopy(DEFAULT_SETTINGS)
    result.update(deepcopy(saved))
    if not isinstance(saved.get("shortcuts"), list):
        result["shortcuts"] = deepcopy(DEFAULT_SETTINGS["shortcuts"])
    remove_fillers = saved.get("remove_fillers")
    result["remove_fillers"] = remove_fillers if type(remove_fillers) is bool else True
    result["text_polish"] = saved.get("text_polish") is True
    return result


def save_settings(settings: dict[str, Any]) -> None:
    """原子写入，保留快捷键、开关与未知字段，避免读到半截文件。"""
    existing = _read_saved_settings()
    payload = deepcopy(existing)
    if not isinstance(payload.get("shortcuts"), list):
        payload["shortcuts"] = deepcopy(DEFAULT_SETTINGS["shortcuts"])
    if type(payload.get("remove_fillers")) is not bool:
        payload["remove_fillers"] = True

    incoming = settings if isinstance(settings, dict) else {}
    if "shortcuts" in incoming:
        shortcuts = incoming.get("shortcuts")
        if isinstance(shortcuts, list):
            payload["shortcuts"] = deepcopy(shortcuts)
    if "remove_fillers" in incoming:
        remove_fillers = incoming.get("remove_fillers")
        if type(remove_fillers) is bool:
            payload["remove_fillers"] = remove_fillers
    for key, value in incoming.items():
        if key not in {"shortcuts", "remove_fillers"}:
            payload[key] = deepcopy(value)

    temporary = SETTINGS_PATH.with_suffix(".json.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8",
        )
        temporary.replace(SETTINGS_PATH)
    finally:
        try:
            if temporary.exists():
                temporary.unlink()
        except OSError:
            pass
