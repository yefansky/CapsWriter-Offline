# coding: utf-8
"""最近输出页面：浅色悬浮圆角卡片列表、整条复制、搜索、滚轮与轻量自动刷新。

只通过 ``core.output_history.list_outputs`` / ``clear_outputs`` 读取和清空记录，
绝不从运行日志、录音或其它文件猜测输出内容。
"""

from __future__ import annotations

import math
import time
import tkinter as tk
import tkinter.font as tkfont
from collections import OrderedDict
from tkinter import messagebox
from typing import Any

from core.runtime_settings import load_settings, save_settings
from cw_ui import (
    PALETTE,
    RADIUS_CARD,
    RADIUS_CONTROL,
    RADIUS_FIELD,
    RoundedButton,
    RoundedEntry,
    RoundedPanel,
    draw_rounded_rect,
    font_spec,
)

try:  # Pillow 只用于复制按钮小图与卡片九宫格圆角，失败时退回 Canvas 圆角。
    from PIL import Image, ImageDraw, ImageFilter, ImageTk

    PIL_AVAILABLE = True
except Exception:  # pragma: no cover - 环境缺少 Pillow 时仍可显示
    Image = ImageDraw = ImageFilter = ImageTk = None
    PIL_AVAILABLE = False

if PIL_AVAILABLE:
    _LANCZOS = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)
    _FLIP_LR = Image.Transpose.FLIP_LEFT_RIGHT
    _FLIP_TB = Image.Transpose.FLIP_TOP_BOTTOM
else:  # pragma: no cover
    _LANCZOS = _FLIP_LR = _FLIP_TB = None


RECENT_LIMIT = 500
REFRESH_INTERVAL_MS = 2000
COPY_FEEDBACK_MS = 1400

# 视觉参数：浅色页面、留白卡片、小型九宫格圆角与共享有界缓存。
CARD_RADIUS = RADIUS_CONTROL
CARD_GAP = 12
COPY_BUTTON_W = 86
COPY_BUTTON_H = 30
COPY_SHADOW_PAD_X = 4
COPY_SHADOW_PAD_TOP = 2
COPY_SHADOW_PAD_BOTTOM = 6
COPY_ICON_LEFT = 12
COPY_ICON_SIZE = 16
ASSET_CACHE_LIMIT = 64


def load_outputs(limit: int = RECENT_LIMIT) -> list[dict]:
    """读取最近输出；延迟导入，便于其它并行模块独立落地与测试替换。"""
    from core.output_history import list_outputs
    return list_outputs(limit=limit)


def clear_outputs() -> None:
    """清空最近输出；延迟导入，避免界面模块启动时强依赖存储实现。"""
    from core.output_history import clear_outputs as _clear_outputs
    return _clear_outputs()


def format_output_time(created_at: Any) -> str:
    """把 Unix 秒转换为本地时间文本；无效时间保持可读而不抛错。"""
    try:
        timestamp = float(created_at)
    except (TypeError, ValueError):
        return "时间未知"
    if timestamp <= 0:
        return "时间未知"
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))
    except (OverflowError, OSError, ValueError):
        return "时间未知"


def normalize_outputs(raw: Any) -> list[dict[str, Any]]:
    """规范化 list_outputs 结果，并按时间倒序稳定排列（最新在上）。"""
    items: list[dict[str, Any]] = []
    if not isinstance(raw, (list, tuple)):
        return items
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        raw_id = entry.get("id", "")
        output_id = raw_id if isinstance(raw_id, str) else str(raw_id)
        raw_text = entry.get("text", "")
        text = raw_text if isinstance(raw_text, str) else str(raw_text)
        try:
            created_at = float(entry.get("created_at", 0.0))
        except (TypeError, ValueError):
            created_at = 0.0
        items.append({"id": output_id, "text": text, "created_at": created_at})
    items.sort(key=lambda item: item["created_at"], reverse=True)
    return items


# --------------------------------------------------------------- colour utils
def _parse_hex_color(value: Any, fallback: tuple[int, int, int] = (0, 0, 0)) -> tuple[int, int, int]:
    """把 Tk 颜色值解析为 RGB；兼容 #RGB / #RRGGBB 与已有三元组。"""
    if isinstance(value, (tuple, list)) and len(value) >= 3:
        try:
            return tuple(max(0, min(255, int(component))) for component in value[:3])
        except (TypeError, ValueError):
            return fallback
    text = str(value or "").strip().lstrip("#")
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) != 6:
        return fallback
    try:
        return tuple(int(text[index:index + 2], 16) for index in (0, 2, 4))
    except ValueError:
        return fallback


def _rgb_hex(rgb: tuple[int, int, int]) -> str:
    return "#{:02X}{:02X}{:02X}".format(
        max(0, min(255, int(rgb[0]))),
        max(0, min(255, int(rgb[1]))),
        max(0, min(255, int(rgb[2]))),
    )


def _mix_rgb(
    first: tuple[int, int, int],
    second: tuple[int, int, int],
    amount: float,
) -> tuple[int, int, int]:
    ratio = max(0.0, min(1.0, float(amount)))
    return tuple(
        int(round(first[index] + (second[index] - first[index]) * ratio))
        for index in range(3)
    )


def _mix_hex(first: Any, second: Any, amount: float) -> str:
    return _rgb_hex(_mix_rgb(_parse_hex_color(first), _parse_hex_color(second), amount))


# --------------------------------------------------------- shared asset cache
def _get_asset_cache(widget: tk.Misc) -> OrderedDict:
    """每个 Tk 解释器共享一份有界 LRU 资源缓存；窗口销毁后随 root 释放。"""
    try:
        root = widget.winfo_toplevel()
    except tk.TclError:
        root = widget
    cache = getattr(root, "_cw_recent_asset_cache", None)
    if cache is None:
        cache = OrderedDict()
        try:
            setattr(root, "_cw_recent_asset_cache", cache)
        except Exception:
            pass
    return cache


def _cache_get(cache: OrderedDict, key: tuple):
    if key in cache:
        value = cache.pop(key)
        cache[key] = value
        return value
    return None


def _cache_put(cache: OrderedDict, key: tuple, value) -> None:
    cache[key] = value
    try:
        cache.move_to_end(key)
    except AttributeError:
        pass
    while len(cache) > ASSET_CACHE_LIMIT:
        cache.popitem(last=False)


def _render_card_corner_tiles(fill_color: Any, radius: int):
    """高倍渲染一个小圆角块，再裁成四角共享的小图，避免每条输出分配大图。"""
    if not PIL_AVAILABLE:
        return None
    radius = max(4, int(radius))
    scale = 4
    size = radius * scale
    full = Image.new("RGBA", (size * 2, size * 2), (0, 0, 0, 0))
    fill = _parse_hex_color(fill_color)
    ImageDraw.Draw(full).rounded_rectangle(
        (0, 0, size * 2 - 1, size * 2 - 1),
        radius=size, fill=(*fill, 255),
    )
    top_left = full.crop((0, 0, size, size)).resize((radius, radius), _LANCZOS)
    top_right = top_left.transpose(_FLIP_LR)
    bottom_left = top_left.transpose(_FLIP_TB)
    bottom_right = top_right.transpose(_FLIP_TB)
    return (top_left, top_right, bottom_left, bottom_right)


def _render_copy_button_pil(
    state: str,
    colors: dict[str, str],
    width: int = COPY_BUTTON_W,
    height: int = COPY_BUTTON_H,
):
    """用 4 倍超采样渲染复制按钮底图：渐变、内高光、接触阴影与双纸片图标。"""
    if not PIL_AVAILABLE:
        return None
    pad_x = COPY_SHADOW_PAD_X
    pad_top = COPY_SHADOW_PAD_TOP
    pad_bottom = COPY_SHADOW_PAD_BOTTOM
    image_w = int(width) + pad_x * 2
    image_h = int(height) + pad_top + pad_bottom
    scale = 4
    total_w = image_w * scale
    total_h = image_h * scale
    x0 = pad_x * scale
    y0 = pad_top * scale
    x1 = (pad_x + int(width)) * scale
    y1 = (pad_top + int(height)) * scale
    radius = max(1, int(height) * scale // 2)

    white = (255, 255, 255)
    black = (0, 0, 0)
    mint_bg = _parse_hex_color(colors.get("mint_bg", "#E8E2FD"))
    mint = _parse_hex_color(colors.get("mint", "#7151D9"))
    mint_text = _parse_hex_color(colors.get("mint_text", "#5736B3"))
    ink = _parse_hex_color(colors.get("ink", "#FFFFFF"))
    background = _parse_hex_color(colors.get("background", "#F8F7FB"))

    if state == "copied":
        top = _mix_rgb(mint, white, 0.18)
        bottom = _mix_rgb(mint, black, 0.10)
        border = (*_mix_rgb(mint, white, 0.35), 225)
        shadow_rgb = _mix_rgb(mint, black, 0.22)
        shadow_alpha = 96
        icon_color = ink
        shine_alpha = 120
    elif state == "hover":
        top = _mix_rgb(mint_bg, white, 0.28)
        bottom = _mix_rgb(mint_bg, mint, 0.18)
        border = (*mint, 190)
        shadow_rgb = _mix_rgb(mint, background, 0.35)
        shadow_alpha = 82
        icon_color = mint_text
        shine_alpha = 150
    else:
        top = _mix_rgb(mint_bg, white, 0.58)
        bottom = _mix_rgb(mint_bg, mint, 0.07)
        border = (*_mix_rgb(mint_bg, mint, 0.28), 190)
        shadow_rgb = _mix_rgb(mint, background, 0.35)
        shadow_alpha = 64
        icon_color = mint_text
        shine_alpha = 130

    canvas = Image.new("RGBA", (total_w, total_h), (0, 0, 0, 0))
    shadow = Image.new("RGBA", (total_w, total_h), (0, 0, 0, 0))
    ImageDraw.Draw(shadow).rounded_rectangle(
        (x0, y0 + 2 * scale, x1, y1 + 2 * scale),
        radius=radius, fill=(*shadow_rgb, shadow_alpha),
    )
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=max(1, int(2.1 * scale))))
    canvas = Image.alpha_composite(canvas, shadow)

    pill_w = int(width) * scale
    pill_h = int(height) * scale
    gradient = Image.new("RGBA", (pill_w, pill_h), (0, 0, 0, 255))
    gradient_draw = ImageDraw.Draw(gradient)
    for row in range(pill_h):
        ratio = row / max(1, pill_h - 1)
        color = _mix_rgb(top, bottom, ratio)
        gradient_draw.line([(0, row), (pill_w, row)], fill=(*color, 255))
    pill_mask = Image.new("L", (pill_w, pill_h), 0)
    ImageDraw.Draw(pill_mask).rounded_rectangle(
        (0, 0, pill_w - 1, pill_h - 1), radius=radius, fill=255,
    )
    pill = Image.new("RGBA", (pill_w, pill_h), (0, 0, 0, 0))
    pill.paste(gradient, (0, 0), pill_mask)

    sheen = Image.new("RGBA", (pill_w, pill_h), (0, 0, 0, 0))
    sheen_draw = ImageDraw.Draw(sheen)
    inset = max(1, int(1.2 * scale))
    inner_radius = max(1, radius - inset)
    sheen_draw.rounded_rectangle(
        (inset, inset, pill_w - 1 - inset, pill_h - 1 - inset),
        radius=inner_radius, outline=(255, 255, 255, shine_alpha),
        width=max(1, int(0.9 * scale)),
    )
    sheen_draw.rounded_rectangle(
        (0, 0, pill_w - 1, pill_h - 1),
        radius=radius, outline=border, width=max(1, int(1.0 * scale)),
    )
    button = Image.alpha_composite(pill, sheen)
    button_layer = Image.new("RGBA", (total_w, total_h), (0, 0, 0, 0))
    button_layer.paste(button, (x0, y0))
    canvas = Image.alpha_composite(canvas, button_layer)

    icon_layer = Image.new("RGBA", (total_w, total_h), (0, 0, 0, 0))
    icon_draw = ImageDraw.Draw(icon_layer)
    icon_x = x0 + COPY_ICON_LEFT * scale
    icon_y = y0 + max(0, (int(height) - COPY_ICON_SIZE) * scale // 2)
    line_width = max(1, int(1.35 * scale))
    icon_fill = (*icon_color, 255)
    # 双纸片线性图标：后片在上，前片遮挡后片，再画两条文本线。
    icon_draw.rounded_rectangle(
        (icon_x + 4 * scale, icon_y, icon_x + 15 * scale, icon_y + 12 * scale),
        radius=int(2 * scale), outline=icon_fill, width=line_width,
    )
    front_fill = _mix_rgb(_mix_rgb(top, bottom, 0.55), white, 0.05)
    icon_draw.rounded_rectangle(
        (icon_x, icon_y + 3 * scale, icon_x + 11 * scale, icon_y + 15 * scale),
        radius=int(2 * scale), fill=(*front_fill, 255),
        outline=icon_fill, width=line_width,
    )
    icon_draw.line(
        (icon_x + 3 * scale, icon_y + 8 * scale, icon_x + 8 * scale, icon_y + 8 * scale),
        fill=icon_fill, width=max(1, int(1.1 * scale)),
    )
    icon_draw.line(
        (icon_x + 3 * scale, icon_y + 11 * scale, icon_x + 7 * scale, icon_y + 11 * scale),
        fill=icon_fill, width=max(1, int(1.1 * scale)),
    )
    canvas = Image.alpha_composite(canvas, icon_layer)
    return canvas.resize((image_w, image_h), _LANCZOS)


def _get_card_corner_images(widget: tk.Misc, colors: dict[str, str], radius: int = CARD_RADIUS):
    cache = _get_asset_cache(widget)
    fill = colors.get("surface", "#FFFFFF")
    key = ("card_corners", int(radius), str(fill))
    cached = _cache_get(cache, key)
    if cached is not None:
        return cached
    if not PIL_AVAILABLE:
        return None
    tiles = _render_card_corner_tiles(fill, radius)
    if tiles is None:
        return None
    images = tuple(ImageTk.PhotoImage(tile, master=widget) for tile in tiles)
    _cache_put(cache, key, images)
    return images


def _get_copy_button_image(
    widget: tk.Misc,
    state: str,
    colors: dict[str, str],
    width: int = COPY_BUTTON_W,
    height: int = COPY_BUTTON_H,
):
    cache = _get_asset_cache(widget)
    key = (
        "copy_button", state, int(width), int(height),
        str(colors.get("background")), str(colors.get("surface")),
        str(colors.get("mint_bg")), str(colors.get("mint")),
        str(colors.get("mint_text")), str(colors.get("ink")),
    )
    cached = _cache_get(cache, key)
    if cached is not None:
        return cached
    if not PIL_AVAILABLE:
        return None
    rendered = _render_copy_button_pil(state, colors, width, height)
    if rendered is None:
        return None
    image = ImageTk.PhotoImage(rendered, master=widget)
    _cache_put(cache, key, image)
    return image


class RemoveFillersToggle(tk.Canvas):
    """圆角“去语气词”复选开关；整段可点击，也支持键盘切换。"""

    def __init__(
        self,
        master: tk.Misc,
        *,
        checked: bool = True,
        label: str = "去语气词",
        command=None,
        colors: dict[str, str] | None = None,
        font: tuple | str = "TkDefaultFont",
        outer_bg: str | None = None,
    ) -> None:
        self.colors = dict(colors or PALETTE)
        self._label = label
        self._checked = bool(checked)
        self._command = command
        self._font = font
        self._outer_bg = self.colors.get(
            outer_bg or "background", outer_bg or self.colors["background"],
        )
        self._hovered = False
        self._focused = False
        self._pressed = False
        self._last_w = 1
        self._last_h = 1
        self._req_w = 96
        self._req_h = 34
        super().__init__(
            master, width=self._req_w, height=self._req_h, background=self._outer_bg,
            highlightthickness=0, borderwidth=0, bd=0, takefocus=1, cursor="hand2",
        )
        self._measure()
        self.bind("<Configure>", self._on_configure, add="+")
        self.bind("<Enter>", self._on_enter, add="+")
        self.bind("<Leave>", self._on_leave, add="+")
        self.bind("<ButtonPress-1>", self._on_press, add="+")
        self.bind("<ButtonRelease-1>", self._on_release, add="+")
        self.bind("<FocusIn>", self._on_focus_in, add="+")
        self.bind("<FocusOut>", self._on_focus_out, add="+")
        self.bind("<Return>", self._on_key_invoke, add="+")
        self.bind("<KP_Enter>", self._on_key_invoke, add="+")
        self.bind("<space>", self._on_key_invoke, add="+")
        self._redraw()

    @property
    def checked(self) -> bool:
        return self._checked

    def set_checked(self, checked: bool) -> None:
        value = bool(checked)
        if value == self._checked:
            return
        self._checked = value
        self._redraw()

    def invoke(self) -> None:
        if self._command is not None:
            self._command()

    def _measure(self) -> None:
        try:
            measure_font = tkfont.Font(root=self, font=self._font)
            text_width = measure_font.measure(self._label)
        except (tk.TclError, TypeError):
            text_width = 54
        self._req_w = max(92, 11 + 16 + 7 + int(text_width) + 11)
        self._req_h = 34
        tk.Canvas.configure(self, width=self._req_w, height=self._req_h)

    def _current_size(self) -> tuple[int, int]:
        w = self._last_w if self._last_w > 1 else self._req_w
        h = self._last_h if self._last_h > 1 else self._req_h
        return max(1, int(w)), max(1, int(h))

    def _on_configure(self, event) -> None:
        self._last_w = max(1, int(event.width))
        self._last_h = max(1, int(event.height))
        self._redraw()

    def _on_enter(self, _event=None) -> None:
        self._hovered = True
        self._redraw()

    def _on_leave(self, _event=None) -> None:
        self._hovered = False
        self._pressed = False
        self._redraw()

    def _on_press(self, _event=None) -> str:
        self._pressed = True
        self.focus_set()
        self._redraw()
        return "break"

    def _on_release(self, event) -> str:
        if not self._pressed:
            return "break"
        self._pressed = False
        self._redraw()
        w, h = self._current_size()
        if 0 <= int(getattr(event, "x", -1)) <= w and 0 <= int(getattr(event, "y", -1)) <= h:
            self.invoke()
        return "break"

    def _on_focus_in(self, _event=None) -> None:
        self._focused = True
        self._redraw()

    def _on_focus_out(self, _event=None) -> None:
        self._focused = False
        self._redraw()

    def _on_key_invoke(self, _event=None) -> str:
        self.invoke()
        return "break"

    def _redraw(self) -> None:
        colors = self.colors
        self.delete("all")
        w, h = self._current_size()
        if self._pressed:
            fill = colors["mint_bg"] if self._checked else colors["surface_alt"]
        elif self._hovered:
            fill = colors["mint_bg"] if self._checked else colors.get("hover", colors["surface_alt"])
        else:
            fill = colors["mint_bg"] if self._checked else colors["surface"]
        outline = colors["mint"] if self._focused else (
            colors.get("border_strong", colors["border"])
            if (self._checked or self._hovered) else colors["border"]
        )
        draw_rounded_rect(
            self, 1, 1, w - 1, h - 1, fill=fill,
            radius=min(RADIUS_CONTROL, max(2.0, (h - 2) / 2)),
            outline=outline, width=(2 if self._focused else 1),
            tags=("cw_filler_toggle_bg",),
        )

        box_size = 16.0
        box_x1 = 12.0
        box_y1 = (h - box_size) / 2
        box_x2 = box_x1 + box_size
        box_y2 = box_y1 + box_size
        box_radius = 5.0
        if self._checked:
            draw_rounded_rect(
                self, box_x1, box_y1, box_x2, box_y2, fill=colors["mint"],
                radius=box_radius, outline="", width=0,
                tags=("cw_filler_toggle_box",),
            )
            self.create_line(
                box_x1 + 3.8, box_y1 + 8.3,
                box_x1 + 7.0, box_y1 + 11.5,
                box_x1 + 12.3, box_y1 + 5.0,
                fill=colors.get("ink", colors.get("white", "#FFFFFF")),
                width=2.2, capstyle=tk.ROUND, joinstyle=tk.ROUND,
                tags=("cw_filler_toggle_check",),
            )
        else:
            box_fill = colors.get("hover", colors["surface_alt"]) if self._hovered else colors["surface_alt"]
            draw_rounded_rect(
                self, box_x1, box_y1, box_x2, box_y2, fill=box_fill,
                radius=box_radius, outline=colors.get("border_strong", colors["border"]),
                width=1, tags=("cw_filler_toggle_box",),
            )

        text_color = colors["mint_text"] if self._checked else (
            colors["text"] if self._hovered else colors["muted"]
        )
        self.create_text(
            box_x2 + 7, h / 2, text=self._label, fill=text_color,
            font=self._font, anchor="w", tags=("cw_filler_toggle_text",),
        )


class RecentOutputsPage(tk.Frame):
    """侧栏第一项“最近输出”的完整页面。"""

    def __init__(
        self,
        parent: tk.Misc,
        manager: Any,
        colors: dict[str, str] | None = None,
    ) -> None:
        self.app = manager
        self.colors = dict(colors or PALETTE)
        super().__init__(parent, background=self.colors["background"])
        self._font = getattr(manager, "_font", None) or self._fallback_font

        self.items: list[dict[str, Any]] = []
        self.filtered_items: list[dict[str, Any]] = []
        self.displayed_ids: list[str] = []
        self.empty_state_kind: str = ""
        self.empty_state_title: str = ""
        self.empty_state_detail: str = ""
        self._load_error: str = ""
        self._signature: tuple | None = None
        self._drawn_once = False
        self._last_canvas_size: tuple[int, int] = (0, 0)
        self._content_height = 1
        self._item_layout: dict[str, tuple[float, float]] = {}
        self._button_items: dict[str, dict[str, Any]] = {}
        self._draw_generation = 0
        self._hovered_copy_id: str | None = None
        self._copied_feedback: dict[str, int] = {}
        self._copy_token = 0
        self._refresh_after_id: str | None = None
        self._search_placeholder_visible = False
        self.remove_fillers = self._read_remove_fillers_setting()
        self.remove_fillers_var = tk.BooleanVar(value=self.remove_fillers)

        self.body_font = self._font(11)
        self.small_font = self._font(9)
        self.bold_small_font = self._font(9, "bold")
        self.title_font = self._font(12, "bold")
        self.detail_font = self._font(9)

        self._build_ui()

    @staticmethod
    def _fallback_font(size: int, weight: str = "normal") -> tuple:
        return font_spec("Microsoft YaHei UI", size, weight)

    @staticmethod
    def _read_remove_fillers_setting() -> bool:
        """读取去语气词开关；配置不可用时保持默认开启，不阻塞页面显示。"""
        try:
            settings = load_settings()
        except Exception:
            return True
        if not isinstance(settings, dict):
            return True
        value = settings.get("remove_fillers", True)
        return value if type(value) is bool else True

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        colors = self.colors
        toolbar = tk.Frame(self, background=colors["background"])
        toolbar.pack(fill="x", pady=(0, 12))
        self.toolbar = toolbar

        self.search_var = tk.StringVar()
        self.search_entry = RoundedEntry(
            toolbar, textvariable=self.search_var, colors=colors,
            outer_bg=colors["background"], font=self.body_font,
            radius=RADIUS_FIELD, height=34,
        )
        self.search_entry.pack(side="left", fill="x", expand=True)
        self.remove_fillers_toggle = RemoveFillersToggle(
            toolbar, checked=self.remove_fillers,
            command=self.toggle_remove_fillers, colors=colors,
            font=self.bold_small_font, outer_bg=colors["background"],
        )
        self.remove_fillers_toggle.pack(side="left", padx=(8, 0))
        self.filler_toggle = self.remove_fillers_toggle
        try:
            text_polish_checked = load_settings().get("text_polish") is True
        except Exception:
            text_polish_checked = False
        self.text_polish_toggle = RemoveFillersToggle(
            toolbar,
            checked=text_polish_checked,
            label="文本润色",
            command=self.toggle_text_polish,
            colors=colors,
            font=self.bold_small_font,
            outer_bg=colors["background"],
        )
        self.text_polish_toggle.pack(side="left", padx=(8, 0))
        self.search_placeholder = tk.Label(
            self.search_entry, text="搜索输出内容或时间", background=colors["surface"],
            foreground=colors["subtle"], font=self.body_font, anchor="w",
        )
        self.search_placeholder.bind(
            "<Button-1>", lambda _event: self.search_entry.focus_set(),
        )
        self.search_var.trace_add("write", self._on_search_changed)
        self.search_entry.bind("<FocusIn>", self._update_search_placeholder, add="+")
        self.search_entry.bind("<FocusOut>", self._update_search_placeholder, add="+")
        self.search_entry.bind("<Escape>", lambda _event: self.clear_search(), add="+")

        self.clear_search_button = RoundedButton(
            toolbar, text="清除", command=self.clear_search, variant="ghost",
            colors=colors, outer_bg=colors["background"], font=self.small_font,
            radius=RADIUS_CONTROL, padx=12, pady=7, state="disabled",
        )
        self.clear_search_button.pack(side="left", padx=(8, 0))

        self.count_label = tk.Label(
            toolbar, text="共 0 条", background=colors["background"],
            foreground=colors["muted"], font=self.small_font, anchor="e",
        )
        self.count_label.pack(side="left", padx=(10, 8))

        self.clear_button = RoundedButton(
            toolbar, text="清空", command=self._confirm_clear, variant="danger",
            style_name="Danger.TButton", colors=colors,
            outer_bg=colors["background"], font=self.small_font,
            radius=RADIUS_CONTROL, padx=14, pady=7, state="disabled",
        )
        self.clear_button.pack(side="right")

        # 列表容器与页面同色、无外框，白色卡片在浅底上独立悬浮。
        self.list_card = RoundedPanel(
            self, colors=colors, fill="panel", outline=None,
            outer_bg=colors["background"], radius=RADIUS_CARD, padding=(6, 6),
        )
        self.list_card.pack(fill="both", expand=True, pady=(0, 0))
        container = self.list_card.body
        container.rowconfigure(0, weight=1)
        container.columnconfigure(0, weight=1)

        self.canvas = tk.Canvas(
            container, background=colors["panel"], highlightthickness=0, borderwidth=0,
            bd=0, yscrollincrement=0, takefocus=1,
        )
        self.canvas.grid(row=0, column=0, sticky="nsew")
        scrollbar_options = {
            "background": colors["surface_alt"],
            "activebackground": colors.get("border_strong", colors["border"]),
            "troughcolor": colors["panel"],
            "relief": "flat", "borderwidth": 0, "highlightthickness": 0,
            "elementborderwidth": 0, "width": 9,
        }
        self.scrollbar = tk.Scrollbar(
            container, orient="vertical", command=self.canvas.yview, **scrollbar_options,
        )
        self.scrollbar.grid(row=0, column=1, sticky="ns", padx=(4, 0))
        self.canvas.configure(yscrollcommand=self.scrollbar.set)

        self.canvas.bind("<Configure>", self._on_canvas_configure, add="+")
        self.canvas.bind("<MouseWheel>", self._on_mousewheel, add="+")
        self.canvas.bind("<Button-4>", self._on_mousewheel, add="+")
        self.canvas.bind("<Button-5>", self._on_mousewheel, add="+")
        self.canvas.bind("<Motion>", self._on_canvas_motion, add="+")
        self.canvas.bind("<Leave>", self._on_canvas_leave, add="+")
        self.canvas.bind("<Button-1>", self._on_canvas_click, add="+")
        self._update_search_placeholder()
        self._update_toolbar()

    # ----------------------------------------------------------- data flow
    def on_show(self) -> None:
        """切换到最近输出页时立即刷新一次，并重置轻量轮询。"""
        if self._refresh_after_id is not None:
            try:
                self.app.after_cancel(self._refresh_after_id)
            except (tk.TclError, AttributeError, TypeError):
                pass
            self._refresh_after_id = None
        self._schedule_refresh(0)

    def _schedule_refresh(self, delay_ms: int | None = None) -> None:
        if self._refresh_after_id is not None:
            return
        delay = REFRESH_INTERVAL_MS if delay_ms is None else max(0, int(delay_ms))
        try:
            if self.app.winfo_exists():
                self._refresh_after_id = self.app.after(delay, self._run_scheduled_refresh)
        except (tk.TclError, AttributeError):
            self._refresh_after_id = None

    def _run_scheduled_refresh(self) -> None:
        self._refresh_after_id = None
        try:
            if getattr(self.app, "_current_page", None) == "recent":
                self.refresh()
        except Exception:
            pass
        try:
            if self.winfo_exists():
                self._schedule_refresh()
        except tk.TclError:
            pass

    def _read_items(self) -> tuple[list[dict[str, Any]], str]:
        try:
            raw = load_outputs(limit=RECENT_LIMIT)
            return normalize_outputs(raw), ""
        except ImportError:
            return [], ""
        except Exception as exc:
            return [], str(exc) or exc.__class__.__name__

    def refresh(self, force: bool = False, preserve_scroll: bool = True) -> bool:
        """读取并比较签名；数据未变化时不重绘，变化时保持阅读位置。"""
        items, error = self._read_items()
        signature = (
            error,
            tuple((item["id"], item["created_at"], item["text"]) for item in items),
        )
        if not force and signature == self._signature:
            self._update_toolbar()
            return False
        anchor = self._capture_scroll_anchor() if preserve_scroll else None
        self.items = items
        self._load_error = error
        self._signature = signature
        self._apply_filter()
        self._redraw(preserve_anchor=anchor)
        self._update_toolbar()
        return True

    def _apply_filter(self) -> None:
        keyword = self.search_var.get().strip().casefold()
        if not keyword:
            self.filtered_items = list(self.items)
            return
        selected: list[dict[str, Any]] = []
        for item in self.items:
            haystack = item.get("text", "").casefold()
            time_text = format_output_time(item.get("created_at", 0.0)).casefold()
            if keyword in haystack or keyword in time_text:
                selected.append(item)
        self.filtered_items = selected

    # -------------------------------------------------------- search / clear
    def _update_search_placeholder(self, *_args: Any) -> None:
        visible = (
            not self.search_var.get().strip()
            and not self.search_entry.has_focus()
        )
        self._search_placeholder_visible = visible
        try:
            if visible:
                self.search_placeholder.place(x=14, rely=0.5, anchor="w")
            else:
                self.search_placeholder.place_forget()
        except tk.TclError:
            pass

    def _on_search_changed(self, *_args: Any) -> None:
        self._update_search_placeholder()
        self._apply_filter()
        self._redraw(preserve_anchor=None)
        self._update_toolbar()

    def clear_search(self) -> str:
        if self.search_var.get():
            self.search_var.set("")
        self._update_search_placeholder()
        return "break"

    def _apply_remove_fillers_ui(self, value: bool) -> None:
        self.remove_fillers = bool(value)
        try:
            self.remove_fillers_var.set(self.remove_fillers)
            self.remove_fillers_toggle.set_checked(self.remove_fillers)
        except tk.TclError:
            pass

    def toggle_text_polish(self) -> bool:
        try:
            new_value = not (load_settings().get("text_polish") is True)
            save_settings({"text_polish": new_value})
        except Exception:
            self._set_status("文本润色设置保存失败，未改变")
            return False
        self.text_polish_toggle.set_checked(new_value)
        state = "开启" if new_value else "关闭"
        self._set_status(f"文本润色已{state}，下一次输入生效，仅处理重复和明确改口")
        return True

    def toggle_remove_fillers(self) -> bool:
        """切换去语气词开关；仅更新下一次输入设置，不改动已存记录。"""
        previous = self.remove_fillers
        target = not previous
        self._apply_remove_fillers_ui(target)
        try:
            save_settings({"remove_fillers": target})
        except Exception:
            self._apply_remove_fillers_ui(previous)
            self._set_status("去语气词设置保存失败，已恢复原状态")
            return False
        state = "已开启" if target else "已关闭"
        self._set_status(f"{state}去语气词，下一次输入生效；不改已存记录")
        return True

    def _update_toolbar(self) -> None:
        query = self.search_var.get().strip()
        if self._load_error:
            count_text = "读取失败"
            count_color = self.colors.get("danger", self.colors["muted"])
        elif query:
            count_text = f"匹配 {len(self.filtered_items)} / {len(self.items)} 条"
            count_color = self.colors["muted"]
        else:
            count_text = f"共 {len(self.items)} 条"
            count_color = self.colors["muted"]
        try:
            self.count_label.configure(text=count_text, foreground=count_color)
            self.clear_button.configure(state=("normal" if self.items else "disabled"))
            self.clear_search_button.configure(state=("normal" if query else "disabled"))
        except tk.TclError:
            pass

    def _confirm_clear(self) -> bool:
        if not self.items:
            return False
        confirmed = messagebox.askyesno(
            "清空最近输出",
            "确定清空全部最近输出吗？\n清空后无法恢复。",
            parent=self.winfo_toplevel(),
        )
        if not confirmed:
            return False
        return self.clear_all()

    def clear_all(self) -> bool:
        try:
            clear_outputs()
        except Exception as exc:
            try:
                messagebox.showerror(
                    "清空失败", f"无法清空最近输出：\n{exc}",
                    parent=self.winfo_toplevel(),
                )
            except tk.TclError:
                pass
            return False
        self._copied_feedback.clear()
        self._hovered_copy_id = None
        self.refresh(force=True, preserve_scroll=False)
        self._set_status("已清空最近输出")
        return True

    # ---------------------------------------------------------------- copy
    def _copy_text(self, text: str) -> None:
        self.clipboard_clear()
        self.clipboard_append(text)
        try:
            self.update_idletasks()
        except tk.TclError:
            pass

    def _copy_item(self, item_id: str) -> bool:
        item = next((entry for entry in self.items if entry["id"] == item_id), None)
        if item is None:
            return False
        self._copy_text(item["text"])
        self._copy_token += 1
        token = self._copy_token
        self._copied_feedback[item_id] = token
        self._refresh_copy_button(item_id)
        self._set_status("已复制最近输出")
        try:
            self.app.after(
                COPY_FEEDBACK_MS,
                lambda: self._expire_copy_feedback(item_id, token),
            )
        except (tk.TclError, AttributeError):
            pass
        return True

    def _expire_copy_feedback(self, item_id: str, token: int) -> None:
        if self._copied_feedback.get(item_id) != token:
            return
        self._copied_feedback.pop(item_id, None)
        self._refresh_copy_button(item_id)

    def _set_status(self, text: str) -> None:
        status = getattr(self.app, "status", None)
        if status is None:
            return
        try:
            status.configure(text=text)
        except tk.TclError:
            pass

    def _copy_button_colors(self, item_id: str) -> tuple[str, str, str, str, str]:
        colors = self.colors
        if item_id in self._copied_feedback:
            return colors["mint"], colors["ink"], "", "已复制", "copied"
        if item_id == self._hovered_copy_id:
            return (
                colors["mint_bg"], colors["mint_text"],
                colors.get("mint", ""), "复制", "hover",
            )
        return colors["mint_bg"], colors["mint_text"], "", "复制", "normal"

    def _refresh_copy_button(self, item_id: str) -> None:
        data = self._button_items.get(item_id)
        if not data:
            return
        fill, fg, outline, label, state = self._copy_button_colors(item_id)
        try:
            self.canvas.itemconfigure(data["bg"], fill=fill, outline=outline)
            self.canvas.itemconfigure(data["text"], text=label, fill=fg)
            image_item = data.get("img")
            if image_item is not None:
                photo = _get_copy_button_image(
                    self.canvas, state, self.colors, COPY_BUTTON_W, COPY_BUTTON_H,
                )
                if photo is not None:
                    self.canvas.itemconfigure(image_item, image=photo)
                    data["photo"] = photo
        except tk.TclError:
            pass

    # ------------------------------------------------------------ scrolling
    def _capture_scroll_anchor(self):
        if not self._item_layout:
            return None
        try:
            top_y = float(self.canvas.canvasy(0))
        except tk.TclError:
            return None
        if top_y <= 1.0:
            return None
        for item_id, (y1, y2) in self._item_layout.items():
            if y1 <= top_y < y2 or (top_y < y1 and y2 > top_y):
                return (item_id, top_y - y1)
        try:
            fraction = float(self.canvas.yview()[0])
        except tk.TclError:
            fraction = 0.0
        return ("__fraction__", fraction)

    def _restore_scroll_anchor(self, anchor) -> None:
        # 画布不做 yscrollincrement 步进对齐，自动刷新后才能把顶部卡片精确停回原处。
        try:
            if not anchor:
                self.canvas.yview_moveto(0.0)
                return
            if anchor[0] == "__fraction__":
                self.canvas.yview_moveto(max(0.0, min(1.0, anchor[1])))
                return
            item_id, offset = anchor
            layout = self._item_layout.get(item_id)
            if layout is None:
                self.canvas.yview_moveto(0.0)
                return
            target = max(0.0, layout[0] + float(offset))
            self.canvas.yview_moveto(target / max(1.0, float(self._content_height)))
        except tk.TclError:
            pass

    def _on_canvas_configure(self, event) -> None:
        size = (max(1, int(event.width)), max(1, int(event.height)))
        if size == self._last_canvas_size:
            return
        self._last_canvas_size = size
        anchor = self._capture_scroll_anchor() if self._drawn_once else None
        self._redraw(preserve_anchor=anchor)

    def _on_mousewheel(self, event) -> str:
        if not self.filtered_items:
            return "break"
        if getattr(event, "num", None) == 4:
            steps = -2
        elif getattr(event, "num", None) == 5:
            steps = 2
        else:
            delta = int(getattr(event, "delta", 0) or 0)
            if delta == 0:
                return "break"
            steps = -2 if delta > 0 else 2
        try:
            self.canvas.yview_scroll(steps, "units")
        except tk.TclError:
            pass
        return "break"

    def _copy_id_at(self, canvas_x: float, canvas_y: float) -> str | None:
        for item_id, data in self._button_items.items():
            if (
                data["x1"] <= canvas_x <= data["x2"]
                and data["y1"] <= canvas_y <= data["y2"]
            ):
                return item_id
        return None

    def _on_canvas_motion(self, event) -> None:
        try:
            cx = self.canvas.canvasx(event.x)
            cy = self.canvas.canvasy(event.y)
        except tk.TclError:
            return
        hovered = self._copy_id_at(cx, cy)
        if hovered == self._hovered_copy_id:
            return
        previous = self._hovered_copy_id
        self._hovered_copy_id = hovered
        if previous:
            self._refresh_copy_button(previous)
        if hovered:
            self._refresh_copy_button(hovered)
        try:
            self.canvas.configure(cursor=("hand2" if hovered else ""))
        except tk.TclError:
            pass

    def _on_canvas_leave(self, _event=None) -> None:
        previous = self._hovered_copy_id
        self._hovered_copy_id = None
        if previous:
            self._refresh_copy_button(previous)
        try:
            self.canvas.configure(cursor="")
        except tk.TclError:
            pass

    def _on_canvas_click(self, event) -> str:
        try:
            cx = self.canvas.canvasx(event.x)
            cy = self.canvas.canvasy(event.y)
        except tk.TclError:
            return "break"
        item_id = self._copy_id_at(cx, cy)
        if item_id is not None:
            self._copy_item(item_id)
        return "break"

    # --------------------------------------------------------------- canvas
    def _card_shadow_fill(self) -> str:
        surface = self.colors.get("panel", self.colors.get("background", "#F8F7FB"))
        ink = self.colors.get("text", "#292638")
        return _mix_hex(surface, ink, 0.055)

    def _draw_card_surface(self, x1: float, y1: float, x2: float, y2: float,
                           shadow_fill: str, corners, tags=("cw_recent_card",)) -> list[int]:
        """绘制一张白色悬浮圆角卡片底；四角复用共享小图，中间只用两块矩形。"""
        canvas = self.canvas
        white = self.colors.get("surface", "#FFFFFF")
        radius = CARD_RADIUS
        ids = [
            draw_rounded_rect(
                canvas, x1, y1 + 2, x2, y2 + 2, fill=shadow_fill,
                radius=radius, outline="", width=0, tags=tags,
            )
        ]
        if corners is not None:
            ids.append(canvas.create_rectangle(
                x1 + radius, y1, x2 - radius, y2,
                fill=white, outline="", tags=tags,
            ))
            ids.append(canvas.create_rectangle(
                x1, y1 + radius, x2, y2 - radius,
                fill=white, outline="", tags=tags,
            ))
            positions = (
                (x1, y1), (x2 - radius, y1),
                (x1, y2 - radius), (x2 - radius, y2 - radius),
            )
            for image, (pos_x, pos_y) in zip(corners, positions):
                ids.append(canvas.create_image(
                    pos_x, pos_y, image=image, anchor="nw", tags=tags,
                ))
        else:
            ids.append(draw_rounded_rect(
                canvas, x1, y1, x2, y2, fill=white,
                radius=radius, outline="", width=0, tags=tags,
            ))
        return ids

    def _redraw(self, preserve_anchor=None) -> None:
        colors = self.colors
        canvas = self.canvas
        canvas.delete("all")
        self.displayed_ids = []
        self._item_layout = {}
        self._button_items = {}
        self._hovered_copy_id = None
        self._draw_generation += 1
        try:
            canvas.configure(cursor="")
        except tk.TclError:
            pass

        raw_w = int(canvas.winfo_width())
        raw_h = int(canvas.winfo_height())
        width = raw_w if raw_w > 1 else max(320, min(640, int(self.winfo_width() or 560) - 40))
        viewport_h = raw_h if raw_h > 1 else 260

        if self._load_error:
            self._draw_empty(
                "读取失败",
                "暂时无法读取最近输出，请稍后重试。",
                kind="error",
                width=width, height=viewport_h,
            )
            self._set_scrollregion(width, max(1, viewport_h), scroll=False)
            self._restore_scroll_anchor(None)
            self._drawn_once = True
            return
        if not self.items:
            self._draw_empty(
                "还没有最近输出",
                "按住快捷键说完后松开，最近 500 条识别结果会出现在这里。",
                kind="empty",
                width=width, height=viewport_h,
            )
            self._set_scrollregion(width, max(1, viewport_h), scroll=False)
            self._restore_scroll_anchor(None)
            self._drawn_once = True
            return
        if not self.filtered_items:
            query = self.search_var.get().strip()
            self._draw_empty(
                f"没有找到“{query}”",
                "换个关键词试试，或点击“清除”恢复全部输出。",
                kind="search",
                width=width, height=viewport_h,
            )
            self._set_scrollregion(width, max(1, viewport_h), scroll=False)
            self._restore_scroll_anchor(None)
            self._drawn_once = True
            return

        self.empty_state_kind = ""
        self.empty_state_title = ""
        self.empty_state_detail = ""

        side_margin = 4
        gap = CARD_GAP
        inner_pad_x = 16
        top_pad = 12
        bottom_pad = 14
        header_h = COPY_BUTTON_H
        copy_w = COPY_BUTTON_W
        copy_h = COPY_BUTTON_H

        corners = _get_card_corner_images(canvas, colors, CARD_RADIUS)
        shadow_fill = self._card_shadow_fill()
        time_color = colors.get("subtle", colors["muted"])

        y = 6.0
        card_x1 = float(side_margin)
        card_x2 = float(max(side_margin + 80, width - side_margin))
        text_width = max(60, int(card_x2 - card_x1 - 2 * inner_pad_x))

        for item in self.filtered_items:
            item_id = item["id"]
            text_value = item.get("text", "")
            display_text = text_value if text_value != "" else "（空输出）"
            any_text = display_text or " "
            canvas_x = card_x1 + inner_pad_x
            time_y = y + top_pad + header_h / 2

            text_id = canvas.create_text(
                canvas_x, y + top_pad + header_h + 10,
                text=any_text, fill=colors["text"], font=self.body_font,
                anchor="nw", justify="left", width=text_width,
                tags=("cw_recent_text",),
            )
            bbox = canvas.bbox(text_id) or (canvas_x, y, canvas_x, y + 18)
            text_height = max(1.0, float(bbox[3] - bbox[1]))
            card_h = top_pad + header_h + 10 + text_height + bottom_pad
            card_y1 = y
            card_y2 = y + card_h

            card_bg_ids = self._draw_card_surface(
                card_x1, card_y1, card_x2, card_y2, shadow_fill, corners,
            )
            for bg_id in card_bg_ids:
                canvas.tag_lower(bg_id, text_id)

            time_text = format_output_time(item.get("created_at", 0.0))
            canvas.create_text(
                canvas_x, time_y, text=time_text, fill=time_color,
                font=self.small_font, anchor="w", tags=("cw_recent_time",),
            )

            btn_fill, btn_fg, btn_outline, btn_label, btn_state = (
                self._copy_button_colors(item_id)
            )
            btn_x2 = card_x2 - inner_pad_x
            btn_x1 = btn_x2 - copy_w
            btn_y1 = y + top_pad
            btn_y2 = btn_y1 + copy_h
            btn_bg_id = draw_rounded_rect(
                canvas, btn_x1, btn_y1, btn_x2, btn_y2,
                fill=btn_fill, radius=copy_h / 2,
                outline=btn_outline, width=(1 if btn_outline else 0),
                tags=("cw_recent_copy_btn",),
            )
            btn_photo = _get_copy_button_image(
                canvas, btn_state, colors, copy_w, copy_h,
            )
            btn_img_id = None
            if btn_photo is not None:
                btn_img_id = canvas.create_image(
                    btn_x1 - COPY_SHADOW_PAD_X, btn_y1 - COPY_SHADOW_PAD_TOP,
                    image=btn_photo, anchor="nw", tags=("cw_recent_copy_img",),
                )
            icon_right = btn_x1 + COPY_ICON_LEFT + COPY_ICON_SIZE
            if btn_img_id is not None:
                text_cx = (icon_right + btn_x2 - 6) / 2
            else:
                text_cx = (btn_x1 + btn_x2) / 2
            btn_text_id = canvas.create_text(
                text_cx, (btn_y1 + btn_y2) / 2,
                text=btn_label, fill=btn_fg, font=self.bold_small_font,
                anchor="center", tags=("cw_recent_copy_text",),
            )
            self._button_items[item_id] = {
                "bg": btn_bg_id,
                "text": btn_text_id,
                "img": btn_img_id,
                "photo": btn_photo,
                "x1": btn_x1, "y1": btn_y1, "x2": btn_x2, "y2": btn_y2,
            }
            self._item_layout[item_id] = (card_y1, card_y2)
            self.displayed_ids.append(item_id)
            y = card_y2 + gap

        content_height = max(1.0, y + 2)
        self._set_scrollregion(width, content_height, scroll=True)
        self._restore_scroll_anchor(preserve_anchor)
        self._drawn_once = True

    def _set_scrollregion(self, width: int, height: float, *, scroll: bool) -> None:
        content_height = max(1.0, float(height))
        self._content_height = content_height
        try:
            self.canvas.configure(
                scrollregion=(0, 0, max(1, int(width)), int(math.ceil(content_height))),
            )
        except tk.TclError:
            pass
        if not scroll:
            try:
                self.canvas.yview_moveto(0.0)
            except tk.TclError:
                pass

    def _draw_empty(self, title: str, detail: str, *, kind: str, width: int, height: int) -> None:
        colors = self.colors
        canvas = self.canvas
        self.empty_state_kind = kind
        self.empty_state_title = title
        self.empty_state_detail = detail
        cx = width / 2
        top = max(12.0, height / 2 - 82)
        icon_x1, icon_y1 = cx - 33, top
        icon_x2, icon_y2 = cx + 33, top + 64
        if kind == "error":
            icon_fill = colors.get("danger_bg", colors["panel"])
            icon_accent = colors.get("danger", colors["mint"])
        else:
            icon_fill = colors["mint_bg"]
            icon_accent = colors["mint"]
        draw_rounded_rect(
            canvas, icon_x1, icon_y1, icon_x2, icon_y2,
            fill=icon_fill, radius=18, outline="", width=0,
            tags=("cw_recent_empty_icon",),
        )
        line_y = icon_y1 + 21
        for offset, length in ((0, 28), (13, 28), (26, 16)):
            canvas.create_line(
                cx - length / 2, line_y + offset, cx + length / 2, line_y + offset,
                fill=icon_accent, width=3, capstyle=tk.ROUND,
                tags=("cw_recent_empty_icon",),
            )
        canvas.create_text(
            cx, icon_y2 + 24, text=title, fill=colors["text"], font=self.title_font,
            anchor="center", justify="center", width=max(160, width - 80),
            tags=("cw_recent_empty_title",),
        )
        canvas.create_text(
            cx, icon_y2 + 52, text=detail, fill=colors["muted"], font=self.detail_font,
            anchor="center", justify="center",
            width=max(160, min(440, width - 80)),
            tags=("cw_recent_empty_detail",),
        )
