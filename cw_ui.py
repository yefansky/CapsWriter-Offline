# coding: utf-8
"""CapsWriter 管理器界面辅助：音频控制台配色、中文排版、响应式断点与快加校验。"""

from __future__ import annotations

import math
import tkinter as tk
import tkinter.font as tkfont
from collections import OrderedDict
from typing import Iterable

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageTk
    HAS_PILLOW = True
    _LANCZOS = Image.Resampling.LANCZOS
except ImportError:  # pragma: no cover - 仅无 Pillow 的极简环境使用多边形回退
    Image = ImageChops = ImageDraw = ImageFilter = ImageTk = None
    HAS_PILLOW = False
    _LANCZOS = None

# 圆角统一 12-14：按钮与输入框约 12，卡片略大但避免大胶囊。
RADIUS_FIELD = 12
RADIUS_CONTROL = 12
RADIUS_STATUS = 12
RADIUS_CARD = 12
RADIUS_LARGE = 14

# 浅色亮面底、品牌主紫、清晰文字与莓红危险色；所有界面颜色从这里统一取用。
PALETTE = {
    "background": "#F8F7FB",
    "sidebar": "#F1EFF8",
    "panel": "#F8F7FB",
    "surface": "#FFFFFF",
    "surface_alt": "#F1EFF7",
    "hover": "#EDE9F9",
    "border": "#E5E1ED",
    "border_strong": "#CFC6E8",
    "text": "#292638",
    "muted": "#656176",
    "subtle": "#777187",
    "mint": "#7151D9",
    "mint_hover": "#6444CC",
    "mint_pressed": "#5638B4",
    "mint_bg": "#E8E2FD",
    "mint_text": "#5736B3",
    "ink": "#FFFFFF",
    "danger": "#B4234F",
    "danger_bg": "#FCE9EF",
    "danger_hover": "#9C1B43",
    "danger_pressed": "#82153A",
    "warning": "#9A6200",
    "selection": "#7151D9",
    "selection_hover": "#6444CC",
    "row_alt": "#F3F0FA",
    "white": "#FFFFFF",
    "log_bg": "#FBFAFE",
    "success": "#167456",
    "success_bg": "#E7F7EF",
}

FONT_CANDIDATES = (
    "Microsoft YaHei UI",
    "Microsoft YaHei",
    "PingFang SC",
    "Noto Sans CJK SC",
    "SimHei",
    "Segoe UI",
)
MONO_FONT_CANDIDATES = ("Cascadia Mono", "Consolas", "Courier New")

WIDE_BREAKPOINT = 980
NARROW_BREAKPOINT = 760

HOTWORD_FILE_HEADER = "# 由 CapsWriter 管理器维护的热词，每行一个"


def select_font_family(available: Iterable[str], candidates: tuple[str, ...] = FONT_CANDIDATES) -> str:
    """从系统可用字体里挑选清晰的中文字体，避免依赖单一系统版本。"""
    available_set = set(available)
    for candidate in candidates:
        if candidate in available_set:
            return candidate
    return candidates[-1]


def font_spec(family: str, size: int, weight: str = "normal") -> tuple:
    """统一生成 Tk 字体元组；Tk 会为含空格的族名自动加花括号。"""
    return (family, size) if weight == "normal" else (family, size, weight)


def layout_mode(width: int) -> str:
    """按窗口宽度返回 wide / compact / narrow，窄屏时收缩侧栏并重排内容。"""
    if width <= 0:
        return "wide"
    if width < NARROW_BREAKPOINT:
        return "narrow"
    if width < WIDE_BREAKPOINT:
        return "compact"
    return "wide"


def sidebar_width(mode: str) -> int:
    """窄侧栏宽度：宽屏也只占少量空间，窄屏进一步收紧。"""
    return {"wide": 164, "compact": 132, "narrow": 104}.get(mode, 164)


def page_padding(mode: str) -> tuple[int, int]:
    """内容区留白随窗口收紧，保证窄屏仍能完整显示首屏操作。"""
    return {"wide": (20, 16), "compact": (14, 12), "narrow": (10, 10)}.get(mode, (20, 16))


def normalize_common_word(raw: str) -> str:
    """快加输入只保留首尾空白以外的原文。"""
    return raw.strip()


def validate_common_word(word: str, existing: Iterable[str]) -> str | None:
    """校验回车快加：空值或已存在的正确词给出明确反馈，否则返回 None。"""
    if not word:
        return "请输入正确词"
    for entry in existing:
        primary = entry.split("|", 1)[0].strip()
        if word == primary or word == entry.strip():
            return f"“{word}”已在常用词中"
    return None


def hotword_primary(entry: str) -> str:
    """取热词条目的主词（第一个 | 之前），用于去重与展示。"""
    return entry.split("|", 1)[0].strip()


def parse_hotword_entries(text: str) -> list[str]:
    """解析热词条目；注释与空行只留在原始文档中，不进入词表。"""
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]


def parse_quick_add_input(text: str) -> list[str]:
    """解析快加输入：支持粘贴多行，忽略空行与注释行。"""
    return parse_hotword_entries(text)


def split_new_hotword_entries(
    entries: Iterable[str], existing: Iterable[str],
) -> tuple[list[str], list[str]]:
    """按主词去重，保留输入顺序；返回（新增条目，重复条目）。"""
    existing_keys = {
        hotword_primary(entry) for entry in existing if entry.strip()
    }
    added: list[str] = []
    duplicates: list[str] = []
    for raw in entries:
        entry = raw.strip()
        if not entry or entry.startswith("#"):
            continue
        key = hotword_primary(entry)
        if not key:
            duplicates.append(entry)
            continue
        if key in existing_keys:
            duplicates.append(entry)
            continue
        added.append(entry)
        existing_keys.add(key)
    return added, duplicates


def _newline_style(text: str) -> str:
    if "\r\n" in text:
        return "\r\n"
    if "\n" in text:
        return "\n"
    if "\r" in text:
        return "\r"
    return "\n"


def append_hotword_entries(
    text: str, entries: Iterable[str], header: str = HOTWORD_FILE_HEADER,
) -> str:
    """在原始文档末尾追加多条热词，保留其它词、别名、注释、空行与换行风格。"""
    cleaned = [
        entry.strip()
        for entry in entries
        if entry.strip() and not entry.lstrip().startswith("#")
    ]
    if not cleaned:
        return text
    newline = _newline_style(text)
    content = text
    if not content.strip():
        content = header + newline
    elif not content.endswith(("\n", "\r")):
        content += newline
    return content + newline.join(cleaned) + newline


def append_hotword_entry(text: str, entry: str, header: str = HOTWORD_FILE_HEADER) -> str:
    """在原始文档末尾追加一条热词，逐字保留其它词、别名、注释与空行。"""
    return append_hotword_entries(text, [entry], header)


def remove_hotword_entries(text: str, entries: Iterable[str]) -> tuple[str, list[str]]:
    """移除指定条目（每条只移除最后一次精确匹配），其它行原样保留。"""
    targets = [entry.strip() for entry in entries if entry.strip()]
    lines = text.splitlines(keepends=True)
    removed: list[str] = []
    for target in targets:
        for index in range(len(lines) - 1, -1, -1):
            line = lines[index]
            stripped = line.strip()
            if stripped and not line.lstrip().startswith("#") and stripped == target:
                del lines[index]
                removed.append(target)
                break
    if not removed:
        return text, []
    return "".join(lines), removed


def remove_hotword_entry(text: str, entry: str) -> tuple[str, bool]:
    """仅移除一条与新增内容完全一致的普通行；注释与后续编辑保持原样。"""
    updated, removed = remove_hotword_entries(text, [entry])
    return updated, bool(removed)


def _content_line_numbers(lines: list[str]) -> list[int]:
    return [
        index for index, line in enumerate(lines)
        if line.strip() and not line.lstrip().startswith("#")
    ]


def remove_hotword_entries_at_indexes(
    text: str, entry_indexes: Iterable[int],
) -> tuple[str, list[tuple[int, str]]]:
    """按解析后的词条序号删除原始行，返回（新文档，[(原行号, 原行文本)]）。"""
    lines = text.splitlines(keepends=True)
    content_lines = _content_line_numbers(lines)
    wanted = sorted({
        content_lines[index]
        for index in entry_indexes
        if 0 <= index < len(content_lines)
    })
    records = [(line_index, lines[line_index]) for line_index in wanted]
    for line_index in reversed(wanted):
        del lines[line_index]
    if not records:
        return text, []
    return "".join(lines), records


def restore_hotword_lines(
    text: str, records: Iterable[tuple[int, str]],
) -> tuple[str, list[str]]:
    """把已删除的原始行恢复到接近原位置，保留期间产生的其它编辑。"""
    lines = text.splitlines(keepends=True)
    restored: list[str] = []
    existing = {line.strip() for line in lines if line.strip()}
    for original_index, raw_line in sorted(records, key=lambda item: item[0]):
        stripped = raw_line.strip()
        if not stripped or stripped in existing:
            continue
        line = raw_line
        insert_at = max(0, min(int(original_index), len(lines)))
        if insert_at < len(lines) and not line.endswith(("\n", "\r")):
            line += _newline_style(text)
        if insert_at == len(lines) and lines and not lines[-1].endswith(("\n", "\r")):
            previous = lines[-1]
            lines[-1] = previous + _newline_style(text)
        lines.insert(insert_at, line)
        existing.add(stripped)
        restored.append(stripped)
    if not restored:
        return text, []
    return "".join(lines), restored


def replace_hotword_target(entry: str, new_target: str) -> str:
    """只替换主词并原样保留 | 之后的别名黑名单与原有间隔。"""
    target = new_target.strip()
    if "|" not in entry:
        return target
    head, separator, tail = entry.partition("|")
    trailing_space = head[len(head.rstrip()):]
    return target + trailing_space + separator + tail


def replace_hotword_entry_at_index(
    text: str, entry_index: int, updated_entry: str,
) -> tuple[str, bool]:
    """按解析后的词条序号替换单行，保留缩进、行尾空格、换行符和其它行。"""
    lines = text.splitlines(keepends=True)
    content_lines = _content_line_numbers(lines)
    if not (0 <= entry_index < len(content_lines)):
        return text, False
    line_index = content_lines[entry_index]
    raw = lines[line_index]
    body = raw.rstrip("\r\n")
    ending = raw[len(body):]
    leading = body[:len(body) - len(body.lstrip())]
    trailing = body[len(body.rstrip()):]
    value = updated_entry.strip()
    lines[line_index] = leading + value + trailing + ending
    return "".join(lines), True


# ---------------------------------------------------------------------------
# 圆角控件：Pillow 超采样抗锯齿、自然微渐变、内高光与柔和接触阴影。
# 无 Pillow 时回退到原有 Canvas 折线绘制；所有图片均做有界缓存并保持引用。
# ---------------------------------------------------------------------------

BUTTON_STYLE_VARIANTS = {
    "Accent.TButton": "accent",
    "InputEnabled.TButton": "accent",
    "InputPaused.TButton": "paused",
    "Card.TButton": "card",
    "Ghost.TButton": "ghost",
    "Collapsible.TButton": "collapsible",
    "Danger.TButton": "danger",
    "Nav.TButton": "nav",
}

STATUS_STYLES = {
    "MicOnline.TLabel": ("success_bg", "success", "success"),
    "MicOffline.TLabel": ("danger_bg", "danger", "danger"),
    "Engine.TLabel": ("surface", "text", "border"),
}

SUPERSAMPLE = 3
IMAGE_CACHE_LIMIT = 192
WIDGET_PHOTO_CACHE_LIMIT = 16
NAV_ICON_SIZE = 16
NAV_ICON_GAP = 6
NAV_ICON_BY_TEXT = {
    "最近输出": "recent",
    "常用词": "words",
    "快捷键": "shortcuts",
    "转换词": "mappings",
    "运行日志": "logs",
    "系统设置": "system",
}

# 有界 LRU：只缓存 PIL 图像，不持有 Tk 解释器对象，控件销毁后不会泄漏。
_IMAGE_CACHE: "OrderedDict[tuple, object]" = OrderedDict()


def round_radius(radius: float, width: float, height: float) -> float:
    """把圆角收紧到矩形半边以内，避免窄控件出现反向圆弧。"""
    return max(0.0, min(float(radius), max(0.0, width) / 2.0, max(0.0, height) / 2.0))


def rounded_rect_points(
    x1: float, y1: float, x2: float, y2: float, radius: float = RADIUS_CARD, steps: int = 10,
) -> list[float]:
    """生成圆角矩形的顺时针折线点；每段圆弧用多段折线逼近真实圆角。"""
    x1, x2 = sorted((float(x1), float(x2)))
    y1, y2 = sorted((float(y1), float(y2)))
    r = round_radius(radius, x2 - x1, y2 - y1)
    if r <= 0:
        return [x1, y1, x2, y1, x2, y2, x1, y2]
    steps = max(3, int(steps))
    corners = (
        (x1 + r, y1 + r, 180.0, 270.0),
        (x2 - r, y1 + r, 270.0, 360.0),
        (x2 - r, y2 - r, 0.0, 90.0),
        (x1 + r, y2 - r, 90.0, 180.0),
    )
    points: list[float] = []
    for cx, cy, start, end in corners:
        for index in range(steps + 1):
            angle = math.radians(start + (end - start) * index / steps)
            points.extend((cx + r * math.cos(angle), cy + r * math.sin(angle)))
    return points


def draw_rounded_rect(
    canvas: tk.Canvas,
    x1: float, y1: float, x2: float, y2: float,
    *, fill: str, radius: float = RADIUS_CARD, outline: str = "", width: int = 1,
    tags: tuple[str, ...] | str = (),
) -> int:
    """在 Canvas 上绘制一个真实圆角矩形，返回 canvas item id。"""
    points = rounded_rect_points(x1, y1, x2, y2, radius)
    return canvas.create_polygon(
        *points, fill=fill, outline=outline, width=(width if outline else 0), tags=tags,
    )


# ------------------------------ 颜色与缓存工具 ------------------------------

def _parse_rgb(color: object) -> tuple[int, int, int]:
    text = str(color or "").strip().lower()
    if text in {"white", "#ffffff"}:
        return (255, 255, 255)
    if text in {"black", "#000000"}:
        return (0, 0, 0)
    if text.startswith("#") and len(text) >= 7:
        try:
            return (int(text[1:3], 16), int(text[3:5], 16), int(text[5:7], 16))
        except ValueError:
            return (0, 0, 0)
    return (0, 0, 0)


def _rgba(color: object, alpha: int = 255) -> tuple[int, int, int, int]:
    r, g, b = _parse_rgb(color)
    return (r, g, b, max(0, min(255, int(alpha))))


def _mix_rgb(first: tuple[int, int, int], second: tuple[int, int, int], amount: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, float(amount)))
    return tuple(int(round(first[index] + (second[index] - first[index]) * t)) for index in range(3))


def _mix_hex(first: object, second: object, amount: float) -> str:
    r, g, b = _mix_rgb(_parse_rgb(first), _parse_rgb(second), amount)
    return f"#{r:02X}{g:02X}{b:02X}"


def _luminance(rgb: tuple[int, int, int]) -> float:
    def channel(value: int) -> float:
        normalized = value / 255.0
        return normalized / 12.92 if normalized <= 0.04045 else ((normalized + 0.055) / 1.055) ** 2.4

    return 0.2126 * channel(rgb[0]) + 0.7152 * channel(rgb[1]) + 0.0722 * channel(rgb[2])


def _cached_render(key: tuple, builder):
    """有界 LRU 图像缓存；同一尺寸与配色只渲染一次，避免悬停重绘卡顿。"""
    image = _IMAGE_CACHE.get(key)
    if image is not None:
        _IMAGE_CACHE.move_to_end(key)
        return image
    image = builder()
    _IMAGE_CACHE[key] = image
    while len(_IMAGE_CACHE) > IMAGE_CACHE_LIMIT:
        _IMAGE_CACHE.popitem(last=False)
    return image


def _photo_for_canvas(widget: tk.Misc, key: tuple, image):
    """为当前控件创建/复用 PhotoImage；引用保存在控件上并随控件生命周期释放。"""
    if image is None or not HAS_PILLOW:
        return None
    cache = widget.__dict__.get("_photo_cache")
    if cache is None:
        cache = OrderedDict()
        widget._photo_cache = cache
    photo = cache.get(key)
    if photo is not None:
        cache.move_to_end(key)
    else:
        photo = ImageTk.PhotoImage(image, master=widget)
        cache[key] = photo
        while len(cache) > WIDGET_PHOTO_CACHE_LIMIT:
            cache.popitem(last=False)
    widget._photo = photo
    return photo


def _render_rounded_image(
    width: int,
    height: int,
    *,
    radius: float = 12.0,
    fill: str = "#FFFFFF",
    outline: str = "",
    outline_width: float = 0.0,
    margins: tuple[float, float, float, float] = (2.0, 2.0, 2.0, 4.0),
    shift: float = 0.0,
    top_light: float = 0.10,
    bottom_dark: float = 0.05,
    shadow_alpha: int = 0,
    shadow_offset: float = 1.25,
    shadow_blur: float = 2.1,
    shadow_color: str = "#3B3354",
    highlight_alpha: int = 0,
    dark_edge_alpha: int = 0,
    focus_color: str = "",
    focus_ring: bool = False,
    draw_body: bool = True,
):
    """超采样绘制圆角背景：柔和阴影、竖向微渐变、边框、内高光与下缘暗边。"""
    w = max(1, int(width))
    h = max(1, int(height))
    scale = SUPERSAMPLE
    canvas_w, canvas_h = w * scale, h * scale
    image = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    left, top, right, bottom = (float(value) for value in margins)
    x1, y1 = left, top + float(shift)
    x2, y2 = w - right, h - bottom + float(shift)
    if x2 <= x1 or y2 <= y1:
        x1, y1, x2, y2 = 0.0, 0.0, float(w), float(h)
    corner = round_radius(radius, x2 - x1, y2 - y1)

    def sc(value: float) -> int:
        return int(round(value * scale))

    box = [sc(x1), sc(y1), sc(x2), sc(y2)]
    corner_px = max(1, sc(corner))

    if draw_body and shadow_alpha > 0:
        shadow_mask = Image.new("L", (canvas_w, canvas_h), 0)
        inset = min(2.5, max(0.0, (x2 - x1) * 0.04))
        sx1 = max(x1 + inset, 0.0)
        sx2 = min(x2 - inset, float(w))
        sy1 = y1 + shadow_offset
        sy2 = y2 + shadow_offset
        if sx2 > sx1 and sy2 > sy1:
            ImageDraw.Draw(shadow_mask).rounded_rectangle(
                [sc(sx1), sc(sy1), sc(sx2), sc(sy2)], radius=corner_px, fill=int(shadow_alpha),
            )
            blur_radius = max(0.2, float(shadow_blur) * scale)
            shadow_mask = shadow_mask.filter(ImageFilter.GaussianBlur(radius=blur_radius))
            shadow_layer = Image.new("RGBA", (canvas_w, canvas_h), _rgba(shadow_color, 255))
            shadow_layer.putalpha(shadow_mask)
            image.alpha_composite(shadow_layer)

    if focus_ring and focus_color:
        ring_mask = Image.new("L", (canvas_w, canvas_h), 0)
        ring_draw = ImageDraw.Draw(ring_mask)
        ring_extra = 1.55
        ring_draw.rounded_rectangle(
            [sc(x1 - ring_extra), sc(y1 - ring_extra), sc(x2 + ring_extra), sc(y2 + ring_extra)],
            radius=max(1, sc(corner + ring_extra)), fill=255,
        )
        ring_draw.rounded_rectangle(box, radius=corner_px, fill=0)
        ring_layer = Image.new("RGBA", (canvas_w, canvas_h), _rgba(focus_color, 255))
        ring_layer.putalpha(ring_mask)
        image.alpha_composite(ring_layer)

    if draw_body:
        body_mask = Image.new("L", (canvas_w, canvas_h), 0)
        ImageDraw.Draw(body_mask).rounded_rectangle(box, radius=corner_px, fill=255)
        fill_rgb = _parse_rgb(fill)
        top_rgb = _mix_rgb(fill_rgb, (255, 255, 255), top_light) if top_light else fill_rgb
        bottom_rgb = _mix_rgb(fill_rgb, (41, 38, 56), bottom_dark) if bottom_dark else fill_rgb
        gradient = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
        gradient_draw = ImageDraw.Draw(gradient)
        y_start = max(0, box[1])
        y_end = min(canvas_h, box[3])
        span = max(1, y_end - y_start)
        for yy in range(y_start, y_end):
            ratio = (yy - y_start) / span
            color = tuple(
                int(round(top_rgb[index] + (bottom_rgb[index] - top_rgb[index]) * ratio))
                for index in range(3)
            )
            gradient_draw.line([(0, yy), (canvas_w, yy)], fill=(color[0], color[1], color[2], 255))
        gradient.putalpha(body_mask)
        image.alpha_composite(gradient)

        if outline and outline_width > 0:
            border_layer = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
            ImageDraw.Draw(border_layer).rounded_rectangle(
                box, radius=corner_px, outline=_rgba(outline, 255), width=max(1, sc(outline_width)),
            )
            alpha = ImageChops.multiply(border_layer.getchannel("A"), body_mask)
            border_layer.putalpha(alpha)
            image.alpha_composite(border_layer)

        inset_px = 0.85
        inner_box = [sc(x1 + inset_px), sc(y1 + inset_px), sc(x2 - inset_px), sc(y2 - inset_px)]
        inner_valid = inner_box[2] > inner_box[0] and inner_box[3] > inner_box[1]
        inner_corner = max(1, sc(max(0.0, corner - inset_px)))
        inner_width = max(1, sc(0.9))

        if highlight_alpha > 0 and inner_valid:
            highlight_mask = Image.new("L", (canvas_w, canvas_h), 0)
            ImageDraw.Draw(highlight_mask).rounded_rectangle(
                inner_box, radius=inner_corner, outline=255, width=inner_width,
            )
            fade_mask = Image.new("L", (canvas_w, canvas_h), 0)
            fade_draw = ImageDraw.Draw(fade_mask)
            fy0 = max(0, inner_box[1])
            fy1 = min(canvas_h, inner_box[3])
            fspan = max(1, fy1 - fy0)
            for yy in range(fy0, fy1):
                ratio = (yy - fy0) / fspan
                fade = max(0.0, 1.0 - ratio / 0.55)
                fade_draw.line([(0, yy), (canvas_w, yy)], fill=int(round(highlight_alpha * fade)))
            highlight_mask = ImageChops.multiply(highlight_mask, fade_mask)
            highlight_layer = Image.new("RGBA", (canvas_w, canvas_h), (255, 255, 255, 255))
            highlight_layer.putalpha(highlight_mask)
            image.alpha_composite(highlight_layer)

        if dark_edge_alpha > 0 and inner_valid:
            dark_mask = Image.new("L", (canvas_w, canvas_h), 0)
            ImageDraw.Draw(dark_mask).rounded_rectangle(
                inner_box, radius=inner_corner, outline=255, width=inner_width,
            )
            fade_mask = Image.new("L", (canvas_w, canvas_h), 0)
            fade_draw = ImageDraw.Draw(fade_mask)
            fy0 = max(0, inner_box[1])
            fy1 = min(canvas_h, inner_box[3])
            fspan = max(1, fy1 - fy0)
            for yy in range(fy0, fy1):
                ratio = (yy - fy0) / fspan
                fade = max(0.0, min(1.0, (ratio - 0.45) / 0.55))
                fade_draw.line([(0, yy), (canvas_w, yy)], fill=int(round(dark_edge_alpha * fade)))
            dark_mask = ImageChops.multiply(dark_mask, fade_mask)
            dark_rgb = _mix_rgb(fill_rgb, (20, 16, 36), 0.42)
            dark_layer = Image.new("RGBA", (canvas_w, canvas_h), (dark_rgb[0], dark_rgb[1], dark_rgb[2], 255))
            dark_layer.putalpha(ImageChops.multiply(dark_mask, body_mask))
            image.alpha_composite(dark_layer)

    if scale > 1:
        image = image.resize((w, h), _LANCZOS)
    return image


def _rounded_photo(widget: tk.Misc, **params):
    key_params = {name: (tuple(value) if isinstance(value, list) else value) for name, value in params.items()}
    key = ("rounded", tuple(sorted(key_params.items())))
    image = _cached_render(key, lambda: _render_rounded_image(**params)) if HAS_PILLOW else None
    return key, _photo_for_canvas(widget, key, image)


# ------------------------------ 导航线性图标 --------------------------------

def _nav_icon_for_text(text: str) -> str | None:
    label = str(text or "").strip()
    if label in NAV_ICON_BY_TEXT:
        return NAV_ICON_BY_TEXT[label]
    for keyword, icon in NAV_ICON_BY_TEXT.items():
        if keyword and (keyword in label or label in keyword):
            return icon
    return None


def _icon_path(draw, points, color, width: int) -> None:
    scaled = [(float(x), float(y)) for x, y in points]
    draw.line(scaled, fill=color, width=width, joint="curve")
    radius = width / 2.0
    for x, y in scaled:
        draw.ellipse([x - radius, y - radius, x + radius, y + radius], fill=color)


def _render_nav_icon(name: str, size: int, color: str):
    scale = 4
    pixels = max(8, int(size)) * scale
    image = Image.new("RGBA", (pixels, pixels), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    k = pixels / 16.0
    ink = _rgba(color, 255)
    stroke = max(1, int(round(1.55 * k)))

    def p(x: float, y: float) -> tuple[float, float]:
        return (x * k, y * k)

    def line(points) -> None:
        _icon_path(draw, [p(x, y) for x, y in points], ink, stroke)

    def circle(cx: float, cy: float, radius: float, outline_only: bool = False) -> None:
        box = [p(cx - radius, cy - radius), p(cx + radius, cy + radius)]
        if outline_only:
            draw.ellipse(box, outline=ink, width=stroke)
        else:
            draw.ellipse(box, fill=ink)

    if name == "recent":
        circle(8.0, 8.0, 5.0, outline_only=True)
        line([(8.0, 4.8), (8.0, 8.2), (10.6, 9.5)])
    elif name == "words":
        line([(4.6, 2.7), (11.4, 2.7), (11.4, 13.3), (8.0, 10.7), (4.6, 13.3), (4.6, 2.7)])
    elif name == "shortcuts":
        draw.rounded_rectangle(
            [p(2.2, 4.5), p(13.8, 11.5)], radius=2.0 * k, outline=ink, width=stroke,
        )
        for x in (5.1, 8.0, 10.9):
            circle(x, 7.0, 0.55)
        line([(5.6, 9.5), (10.4, 9.5)])
    elif name == "mappings":
        line([(2.6, 5.4), (13.2, 5.4)])
        line([(10.8, 3.3), (13.2, 5.4), (10.8, 7.5)])
        line([(13.4, 10.6), (2.8, 10.6)])
        line([(5.2, 8.5), (2.8, 10.6), (5.2, 12.7)])
    elif name == "logs":
        draw.rounded_rectangle(
            [p(3.5, 2.4), p(12.5, 13.6)], radius=1.7 * k, outline=ink, width=stroke,
        )
        line([(5.8, 6.1), (10.2, 6.1)])
        line([(5.8, 8.4), (10.2, 8.4)])
        line([(5.8, 10.7), (9.2, 10.7)])
    elif name == "system":
        draw.ellipse(
            [p(4.3, 4.3), p(11.7, 11.7)], outline=ink, width=stroke,
        )
        circle(8.0, 8.0, 1.15)
        for index in range(8):
            angle = math.radians(index * 45.0)
            start = (8.0 + 3.85 * math.cos(angle), 8.0 + 3.85 * math.sin(angle))
            end = (8.0 + 5.5 * math.cos(angle), 8.0 + 5.5 * math.sin(angle))
            draw.line([p(*start), p(*end)], fill=ink, width=max(1, int(round(1.5 * k))))
    else:
        circle(8.0, 8.0, 2.2)

    return image.resize((int(size), int(size)), _LANCZOS)


def _nav_icon_photo(widget: tk.Misc, name: str, size: int, color: str):
    key = ("nav_icon", str(name), int(size), str(color))
    image = _cached_render(key, lambda: _render_nav_icon(name, size, color)) if HAS_PILLOW else None
    return key, _photo_for_canvas(widget, key, image)


class RoundedButton(tk.Canvas):
    """Pillow 抗锯齿立体圆角按钮：渐变、高光、暗边、阴影与清晰状态反馈。"""

    def __init__(
        self,
        master: tk.Misc,
        text: str = "",
        command=None,
        *,
        colors: dict[str, str] | None = None,
        variant: str = "card",
        style_name: str | None = None,
        outer_bg: str | None = None,
        font: tuple | str = "TkDefaultFont",
        radius: float = RADIUS_CONTROL,
        padx: int = 14,
        pady: int = 8,
        min_width: int = 0,
        width: int | None = None,
        height: int | None = None,
        align: str = "center",
        icon: str | None = None,
        state: str = "normal",
        takefocus: bool = True,
        **_kwargs,
    ) -> None:
        self._initialized = False
        self.colors = dict(colors or PALETTE)
        self._canvas_bg = outer_bg or self.colors["background"]
        self._text = str(text)
        self._command = command
        self._font = font
        self._radius = radius
        self._padx = padx
        self._pady = pady
        self._min_width = min_width
        self._fixed_width = width
        self._fixed_height = height
        self._align = align
        self._state = state
        self._takefocus = takefocus
        self._style_name = style_name
        self._variant = BUTTON_STYLE_VARIANTS.get(style_name or "", variant)
        self._explicit_icon = icon
        self._hovered = False
        self._pressed = False
        self._focused = False
        self._req_w = 1
        self._req_h = 1
        self._last_w = 1
        self._last_h = 1
        self._measured_text_width = 0
        self._measured_text_height = 0
        self._render_key = None
        self._icon_key = None
        self._photo = None
        self._photo_cache = OrderedDict()
        self._apply_variant(self._variant)
        self._icon_name = self._resolve_icon(icon)
        super().__init__(
            master, width=1, height=1, background=self._canvas_bg, highlightthickness=0,
            borderwidth=0, bd=0, takefocus=(1 if takefocus else 0), cursor="hand2",
        )
        self._initialized = True
        super().bind("<Configure>", self._on_configure, add="+")
        super().bind("<Enter>", self._on_enter, add="+")
        super().bind("<Leave>", self._on_leave, add="+")
        super().bind("<ButtonPress-1>", self._on_press, add="+")
        super().bind("<ButtonRelease-1>", self._on_release, add="+")
        super().bind("<FocusIn>", self._on_focus_in, add="+")
        super().bind("<FocusOut>", self._on_focus_out, add="+")
        super().bind("<Return>", self._on_key_invoke, add="+")
        super().bind("<KP_Enter>", self._on_key_invoke, add="+")
        super().bind("<space>", self._on_key_invoke, add="+")
        self._update_size()
        self._redraw()

    def _resolve_icon(self, explicit: str | None) -> str | None:
        if explicit:
            return str(explicit)
        if self._variant == "nav":
            return _nav_icon_for_text(self._text)
        return None

    def _apply_variant(self, variant: str) -> None:
        c = self.colors
        self._variant = variant
        if variant == "accent":
            self._fill = c["mint"]
            self._hover_fill = c["mint_hover"]
            self._pressed_fill = c["mint_pressed"]
            self._text_color = c["ink"]
            self._hover_text_color = c["ink"]
            self._pressed_text_color = c["ink"]
            self._disabled_fill = c["surface_alt"]
            self._disabled_text = c["subtle"]
            self._outline = ""
            self._focus_color = c["mint_pressed"]
            self._border_width = 0
            self._elevated = True
        elif variant == "paused":
            self._fill = c["danger_bg"]
            self._hover_fill = c["danger"]
            self._pressed_fill = c["danger_pressed"]
            self._text_color = c["danger"]
            self._hover_text_color = c["ink"]
            self._pressed_text_color = c["ink"]
            self._disabled_fill = c["surface_alt"]
            self._disabled_text = c["subtle"]
            self._outline = c["danger"]
            self._focus_color = c["mint"]
            self._border_width = 1
            self._elevated = True
        elif variant == "ghost":
            self._fill = self._canvas_bg
            self._hover_fill = c["hover"]
            self._pressed_fill = c["surface_alt"]
            self._text_color = c["muted"]
            self._hover_text_color = c["text"]
            self._pressed_text_color = c["text"]
            self._disabled_fill = self._canvas_bg
            self._disabled_text = c["subtle"]
            self._outline = ""
            self._focus_color = c["mint"]
            self._border_width = 0
            self._elevated = False
        elif variant == "collapsible":
            self._fill = self._canvas_bg
            self._hover_fill = c["hover"]
            self._pressed_fill = c["surface_alt"]
            self._text_color = c["mint_text"]
            self._hover_text_color = c["mint_pressed"]
            self._pressed_text_color = c["mint_pressed"]
            self._disabled_fill = self._canvas_bg
            self._disabled_text = c["subtle"]
            self._outline = ""
            self._focus_color = c["mint"]
            self._border_width = 0
            self._elevated = False
        elif variant == "danger":
            self._fill = c["surface"]
            self._hover_fill = c["danger_bg"]
            self._pressed_fill = c["danger_pressed"]
            self._text_color = c["danger"]
            self._hover_text_color = c["danger_hover"]
            self._pressed_text_color = c["ink"]
            self._disabled_fill = c["surface_alt"]
            self._disabled_text = c["subtle"]
            self._outline = c["border"]
            self._focus_color = c["mint"]
            self._border_width = 1
            self._elevated = True
        elif variant == "nav":
            self._fill = c["sidebar"]
            self._hover_fill = c["hover"]
            self._pressed_fill = c["surface_alt"]
            self._text_color = c["muted"]
            self._hover_text_color = c["text"]
            self._pressed_text_color = c["text"]
            self._disabled_fill = c["sidebar"]
            self._disabled_text = c["subtle"]
            self._outline = ""
            self._focus_color = c["mint"]
            self._border_width = 0
            self._elevated = False
        else:
            self._fill = c["surface"]
            self._hover_fill = c["hover"]
            self._pressed_fill = c["surface_alt"]
            self._text_color = c["text"]
            self._hover_text_color = c["text"]
            self._pressed_text_color = c["text"]
            self._disabled_fill = c["surface_alt"]
            self._disabled_text = c["subtle"]
            self._outline = c["border"]
            self._focus_color = c["mint"]
            self._border_width = 1
            self._elevated = True

    def _update_size(self) -> None:
        try:
            measure_font = tkfont.Font(root=self, font=self._font)
        except (tk.TclError, TypeError):
            measure_font = tkfont.Font(root=self, font="TkDefaultFont")
        lines = (self._text or "").split("\n") or [""]
        text_width = max(measure_font.measure(line) for line in lines)
        text_height = measure_font.metrics("linespace") * len(lines)
        self._measured_text_width = text_width
        self._measured_text_height = text_height
        icon_extra = (NAV_ICON_SIZE + NAV_ICON_GAP) if self._icon_name else 0
        natural_width = max(self._min_width, text_width + icon_extra + 2 * self._padx)
        natural_height = text_height + 2 * self._pady
        if self._fixed_width is not None:
            natural_width = max(natural_width, int(self._fixed_width))
        if self._fixed_height is not None:
            natural_height = max(natural_height, int(self._fixed_height))
        self._req_w = max(1, int(math.ceil(natural_width)))
        self._req_h = max(1, int(math.ceil(natural_height)))
        if self._initialized:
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
        if self._state != "disabled":
            self._redraw()

    def _on_leave(self, _event=None) -> None:
        self._hovered = False
        self._pressed = False
        self._redraw()

    def _on_press(self, _event=None) -> None:
        if self._state == "disabled":
            return
        self._pressed = True
        self._redraw()

    def _on_release(self, event) -> None:
        if self._state == "disabled":
            return
        was_pressed = self._pressed
        self._pressed = False
        self._redraw()
        if not was_pressed:
            return
        w, h = self._current_size()
        if 0 <= int(getattr(event, "x", -1)) <= w and 0 <= int(getattr(event, "y", -1)) <= h:
            self.invoke()

    def _on_focus_in(self, _event=None) -> None:
        self._focused = True
        self._redraw()

    def _on_focus_out(self, _event=None) -> None:
        self._focused = False
        self._redraw()

    def _on_key_invoke(self, _event=None) -> str:
        if self._state != "disabled":
            self.invoke()
        return "break"

    def invoke(self) -> None:
        if self._state == "disabled" or self._command is None:
            return
        self._command()

    def _visual_state(self):
        disabled = self._state == "disabled"
        pressed = self._pressed and not disabled
        hovered = self._hovered and not disabled
        focused = self._focused and self._takefocus and not disabled
        if disabled:
            fill = self._disabled_fill
            fg = self._disabled_text
            if self._outline or self._variant in {"accent", "paused", "card", "danger"}:
                outline = self.colors.get("border", "")
                border_width = 1
            else:
                outline = ""
                border_width = 0
        else:
            if pressed:
                fill = self._pressed_fill
                fg = self._pressed_text_color
            elif hovered:
                fill = self._hover_fill
                fg = self._hover_text_color
            else:
                fill = self._fill
                fg = self._text_color
            outline = self._outline
            border_width = self._border_width
            if outline and border_width and self._variant in {"danger", "paused"}:
                if pressed:
                    outline = _mix_hex(fill, "#000000", 0.16)
                elif hovered:
                    outline = _mix_hex(fill, "#000000", 0.08)
        return disabled, pressed, hovered, focused, fill, fg, outline, border_width

    def _redraw(self) -> None:
        if not getattr(self, "_initialized", False):
            return
        w, h = self._current_size()
        self.delete("all")
        disabled, pressed, hovered, focused, fill, fg, outline, border_width = self._visual_state()
        focus_ring = bool(focused and self._focus_color)
        same_as_backdrop = str(fill).lower() == str(self._canvas_bg).lower()
        draw_body = (not same_as_backdrop) or bool(outline) or bool(border_width) or focus_ring
        shift = 1.0 if pressed else 0.0
        if disabled or not draw_body:
            shadow_alpha = 0
        elif pressed:
            shadow_alpha = 18
        elif hovered:
            shadow_alpha = 44 if self._elevated else 24
        else:
            shadow_alpha = 34 if self._elevated else (16 if not same_as_backdrop else 0)
        fill_lum = _luminance(_parse_rgb(fill))
        if fill_lum > 0.82:
            highlight_alpha = 0
            dark_edge_alpha = 34
        else:
            highlight_alpha = 84 if hovered else 70
            dark_edge_alpha = 50
        params = {
            "width": w,
            "height": h,
            "radius": self._radius,
            "fill": fill,
            "outline": outline,
            "outline_width": float(border_width) if outline else 0.0,
            "margins": (2.0, 2.0, 2.0, 4.0),
            "shift": shift,
            "top_light": 0.15 if hovered else 0.10,
            "bottom_dark": 0.055,
            "shadow_alpha": int(shadow_alpha),
            "shadow_offset": 0.35 if pressed else (1.4 if hovered else 1.25),
            "shadow_blur": 1.0 if pressed else (2.3 if hovered else 2.1),
            "shadow_color": "#3B3354",
            "highlight_alpha": int(highlight_alpha),
            "dark_edge_alpha": int(dark_edge_alpha),
            "focus_color": self._focus_color if focus_ring else "",
            "focus_ring": focus_ring,
            "draw_body": draw_body,
        }
        key, photo = _rounded_photo(self, **params)
        self._render_key = key
        if photo is not None:
            self.create_image(0, 0, image=photo, anchor="nw", tags=("cw_button_bg",))
        else:
            draw_rounded_rect(
                self, 2, 2 + shift, w - 2, h - 4 + shift, fill=fill, radius=self._radius,
                outline=outline, width=border_width, tags=("cw_button_bg",),
            )

        center_y = h / 2.0 - 1.0 + shift
        icon_extra = 0
        if self._icon_name:
            icon_extra = NAV_ICON_SIZE + NAV_ICON_GAP
            if self._align == "w":
                icon_cx = self._padx + NAV_ICON_SIZE / 2.0
                text_x = self._padx + icon_extra
                anchor = "w"
            elif self._align == "e":
                text_x = w - self._padx
                anchor = "e"
                icon_cx = text_x - self._measured_text_width - NAV_ICON_GAP - NAV_ICON_SIZE / 2.0
            else:
                group_width = NAV_ICON_SIZE + NAV_ICON_GAP + self._measured_text_width
                start_x = max(self._padx, (w - group_width) / 2.0)
                icon_cx = start_x + NAV_ICON_SIZE / 2.0
                text_x = start_x + icon_extra
                anchor = "w"
            icon_key, icon_photo = _nav_icon_photo(self, self._icon_name, NAV_ICON_SIZE, fg)
            self._icon_key = icon_key
            if icon_photo is not None:
                self.create_image(
                    icon_cx, center_y, image=icon_photo, anchor="center", tags=("cw_nav_icon",),
                )
        else:
            if self._align == "w":
                text_x = self._padx
                anchor = "w"
            elif self._align == "e":
                text_x = w - self._padx
                anchor = "e"
            else:
                text_x = w / 2.0
                anchor = "center"

        self.create_text(
            text_x, center_y, text=self._text, fill=fg, font=self._font, anchor=anchor,
            justify="left", tags=("cw_button_text",),
        )

    def configure(self, cnf=None, **kwargs):
        if not getattr(self, "_initialized", False):
            return super().configure(cnf, **kwargs)
        if isinstance(cnf, dict):
            kwargs = {**cnf, **kwargs}
        redraw = False
        resize = False
        if "text" in kwargs:
            self._text = str(kwargs.pop("text"))
            self._icon_name = self._resolve_icon(self._explicit_icon)
            redraw = True
            resize = True
        if "command" in kwargs:
            self._command = kwargs.pop("command")
        if "state" in kwargs:
            self._state = str(kwargs.pop("state"))
            redraw = True
        if "font" in kwargs:
            self._font = kwargs.pop("font")
            redraw = True
            resize = True
        if "style" in kwargs:
            style_name = kwargs.pop("style")
            self._style_name = style_name
            self._apply_variant(BUTTON_STYLE_VARIANTS.get(style_name, self._variant))
            self._icon_name = self._resolve_icon(self._explicit_icon)
            redraw = True
            resize = True
        if "icon" in kwargs:
            self._explicit_icon = kwargs.pop("icon")
            self._icon_name = self._resolve_icon(self._explicit_icon)
            redraw = True
            resize = True
        if "background" in kwargs or "bg" in kwargs:
            value = kwargs.pop("background", kwargs.pop("bg", None))
            if value is not None:
                self._fill = self.colors.get(value, value)
                redraw = True
        if "foreground" in kwargs or "fg" in kwargs:
            value = kwargs.pop("foreground", kwargs.pop("fg", None))
            if value is not None:
                self._text_color = self.colors.get(value, value)
                redraw = True
        if "activebackground" in kwargs:
            value = kwargs.pop("activebackground")
            self._hover_fill = self.colors.get(value, value)
            redraw = True
        if "activeforeground" in kwargs:
            value = kwargs.pop("activeforeground")
            resolved = self.colors.get(value, value)
            self._hover_text_color = resolved
            self._pressed_text_color = resolved
            redraw = True
        if "radius" in kwargs:
            self._radius = float(kwargs.pop("radius"))
            redraw = True
        if "padx" in kwargs:
            self._padx = int(kwargs.pop("padx"))
            resize = True
            redraw = True
        if "pady" in kwargs:
            self._pady = int(kwargs.pop("pady"))
            resize = True
            redraw = True
        if "align" in kwargs:
            self._align = kwargs.pop("align")
            redraw = True
        if "takefocus" in kwargs:
            self._takefocus = bool(kwargs.pop("takefocus"))
            tk.Canvas.configure(self, takefocus=(1 if self._takefocus else 0))
            redraw = True
        if "outer_bg" in kwargs:
            value = kwargs.pop("outer_bg")
            self._canvas_bg = self.colors.get(value, value)
            tk.Canvas.configure(self, background=self._canvas_bg)
            redraw = True
        if kwargs:
            result = super().configure(**kwargs)
        else:
            result = None
        if resize:
            self._update_size()
        if redraw:
            self._redraw()
        return result

    config = configure

    def cget(self, key):
        name = str(key)
        if name == "text":
            return self._text
        if name == "style":
            return self._style_name
        if name == "state":
            return self._state
        if name == "command":
            return self._command
        if name == "font":
            return self._font
        if name in {"background", "bg"}:
            return self._fill
        if name in {"foreground", "fg"}:
            return self._text_color
        if name == "activebackground":
            return self._hover_fill
        return super().cget(key)


class RoundedLabel(tk.Canvas):
    """抗锯齿圆角状态标签：替代方角 ttk.Label，保留 style/text 读写与自动换行。"""

    def __init__(
        self,
        master: tk.Misc,
        text: str = "",
        *,
        style: str = "Engine.TLabel",
        colors: dict[str, str] | None = None,
        outer_bg: str | None = None,
        font: tuple | str = "TkDefaultFont",
        radius: float = RADIUS_STATUS,
        padx: int = 12,
        pady: int = 7,
        wraplength: int = 0,
    ) -> None:
        self.colors = dict(colors or PALETTE)
        self._text = str(text)
        self._style = style
        self._font = font
        self._radius = radius
        self._padx = padx
        self._pady = pady
        self._wraplength = wraplength
        self._outer_bg = outer_bg or self.colors["panel"]
        self._applied_height = 0
        self._last_w = 1
        self._render_key = None
        self._photo = None
        self._photo_cache = OrderedDict()
        super().__init__(
            master, width=1, height=1, background=self._outer_bg, highlightthickness=0,
            borderwidth=0, bd=0,
        )
        self.bind("<Configure>", self._on_configure, add="+")
        self._redraw()

    def _style_colors(self) -> tuple[str, str, str]:
        fill_key, fg_key, outline_key = STATUS_STYLES.get(
            self._style, ("surface", "text", "border"),
        )
        return (
            self.colors.get(fill_key, self.colors["surface"]),
            self.colors.get(fg_key, self.colors["text"]),
            self.colors.get(outline_key, self.colors["border"]),
        )

    def _on_configure(self, event=None) -> None:
        if event is not None:
            self._last_w = max(1, int(event.width))
        self._redraw()

    def _redraw(self) -> None:
        self.delete("all")
        w = self._last_w if self._last_w > 1 else max(1, self.winfo_width())
        fill, fg, outline = self._style_colors()
        if self._wraplength and self._wraplength > 0:
            wrap = max(40, int(self._wraplength) - 2 * self._padx)
        elif w > 1:
            wrap = max(40, w - 2 * self._padx)
        else:
            wrap = 0
        text_id = self.create_text(
            self._padx, self._pady, text=self._text, fill=fg, font=self._font,
            anchor="nw", justify="left", width=(wrap if wrap else 0),
            tags=("cw_status_text",),
        )
        bbox = self.bbox(text_id) or (0, 0, 0, 0)
        content_h = max(1, bbox[3] - self._pady)
        target_h = max(1, int(math.ceil(content_h + 2 * self._pady)))
        if target_h != self._applied_height:
            self._applied_height = target_h
            tk.Canvas.configure(self, height=target_h)
        draw_w = max(w, self._padx * 2 + 1)
        params = {
            "width": draw_w,
            "height": target_h,
            "radius": self._radius,
            "fill": fill,
            "outline": outline,
            "outline_width": 1.0,
            "margins": (0.5, 0.5, 0.5, 0.5),
            "shift": 0.0,
            "top_light": 0.035,
            "bottom_dark": 0.025,
            "shadow_alpha": 0,
            "highlight_alpha": 42,
            "dark_edge_alpha": 24,
            "focus_color": "",
            "focus_ring": False,
            "draw_body": True,
        }
        key, photo = _rounded_photo(self, **params)
        self._render_key = key
        if photo is not None:
            bg_id = self.create_image(0, 0, image=photo, anchor="nw", tags=("cw_status_bg",))
        else:
            bg_id = draw_rounded_rect(
                self, 1, 1, draw_w - 1, target_h - 1, fill=fill, radius=self._radius,
                outline=outline, width=1, tags=("cw_status_bg",),
            )
        self.tag_lower(bg_id)

    def configure(self, cnf=None, **kwargs):
        if isinstance(cnf, dict):
            kwargs = {**cnf, **kwargs}
        redraw = False
        if "text" in kwargs:
            self._text = str(kwargs.pop("text"))
            redraw = True
        if "style" in kwargs:
            self._style = kwargs.pop("style")
            redraw = True
        if "font" in kwargs:
            self._font = kwargs.pop("font")
            redraw = True
        if "wraplength" in kwargs:
            self._wraplength = int(kwargs.pop("wraplength") or 0)
            redraw = True
        if "radius" in kwargs:
            self._radius = float(kwargs.pop("radius"))
            redraw = True
        if kwargs:
            result = super().configure(**kwargs)
        else:
            result = None
        if redraw:
            self._redraw()
        return result

    config = configure

    def cget(self, key):
        name = str(key)
        if name == "text":
            return self._text
        if name == "style":
            return self._style
        if name == "font":
            return self._font
        if name == "wraplength":
            return self._wraplength
        if name in {"background", "bg"}:
            fill, _fg, _outline = self._style_colors()
            return fill
        if name in {"foreground", "fg"}:
            _fill, fg, _outline = self._style_colors()
            return fg
        return super().cget(key)


class RoundedPanel(tk.Frame):
    """抗锯齿圆角卡片容器：外层负责布局，内部 ``body`` 放置原有页面内容。"""

    def __init__(
        self,
        master: tk.Misc,
        *,
        colors: dict[str, str] | None = None,
        fill: str = "panel",
        outline: str | None = "border",
        outer_bg: str | None = None,
        radius: float = RADIUS_CARD,
        padding: tuple[int, int] = (14, 12),
    ) -> None:
        self.colors = dict(colors or PALETTE)
        self._fill_key = fill
        self._outline_key = outline
        self._outer_bg = self.colors.get(outer_bg or "background", outer_bg or self.colors["background"])
        self._radius = radius
        self._padding = padding
        self._render_key = None
        self._photo = None
        self._photo_cache = OrderedDict()
        super().__init__(master, background=self._outer_bg, highlightthickness=0, borderwidth=0)
        self._canvas = tk.Canvas(
            self, background=self._outer_bg, highlightthickness=0, borderwidth=0, bd=0,
        )
        self._canvas.place(x=0, y=0, relwidth=1.0, relheight=1.0)
        pad_x = max(6, int(padding[0]))
        pad_y = max(6, int(padding[1]))
        self.body = tk.Frame(self, background=self._fill_color(), highlightthickness=0, borderwidth=0)
        self.body.pack(fill="both", expand=True, padx=pad_x, pady=pad_y)
        self.bind("<Configure>", self._on_configure, add="+")

    def _fill_color(self) -> str:
        return self.colors.get(self._fill_key, self._fill_key)

    def _outline_color(self) -> str:
        if not self._outline_key:
            return ""
        return self.colors.get(self._outline_key, self._outline_key)

    def _on_configure(self, event=None) -> None:
        if event is not None:
            w, h = int(event.width), int(event.height)
        else:
            w, h = self.winfo_width(), self.winfo_height()
        if w <= 1 or h <= 1:
            return
        self._canvas.delete("all")
        outline = self._outline_color()
        params = {
            "width": w,
            "height": h,
            "radius": self._radius,
            "fill": self._fill_color(),
            "outline": outline,
            "outline_width": 1.0 if outline else 0.0,
            "margins": (0.5, 0.5, 0.5, 0.5),
            "shift": 0.0,
            "top_light": 0.012,
            "bottom_dark": 0.015,
            "shadow_alpha": 0,
            "highlight_alpha": 0,
            "dark_edge_alpha": 0,
            "focus_color": "",
            "focus_ring": False,
            "draw_body": True,
        }
        key, photo = _rounded_photo(self, **params)
        self._render_key = key
        if photo is not None:
            self._canvas.create_image(0, 0, image=photo, anchor="nw", tags=("cw_panel_bg",))
        else:
            draw_rounded_rect(
                self._canvas, 1, 1, w - 1, h - 1, fill=self._fill_color(),
                radius=self._radius, outline=outline, width=1, tags=("cw_panel_bg",),
            )


class RoundedEntry(tk.Frame):
    """带抗锯齿圆角外缘的输入框容器；对内继续提供 Entry 的常用方法。"""

    def __init__(
        self,
        master: tk.Misc,
        textvariable: tk.Variable | None = None,
        *,
        colors: dict[str, str] | None = None,
        outer_bg: str | None = None,
        font: tuple | str = "TkDefaultFont",
        radius: float = RADIUS_FIELD,
        height: int = 34,
        width: int | None = None,
        show: str | None = None,
        state: str = "normal",
    ) -> None:
        self.colors = dict(colors or PALETTE)
        self._outer_bg = self.colors.get(outer_bg or "background", outer_bg or self.colors["background"])
        self._radius = radius
        self._font = font
        self._focused = False
        self._last_w = 1
        self._last_h = 1
        self._render_key = None
        self._photo = None
        self._photo_cache = OrderedDict()
        super().__init__(master, background=self._outer_bg, highlightthickness=0, borderwidth=0)
        self.pack_propagate(False)
        self.grid_propagate(False)
        if width is not None:
            super().configure(width=int(width))
        super().configure(height=max(24, int(height)))
        self._canvas = tk.Canvas(
            self, background=self._outer_bg, highlightthickness=0, borderwidth=0, bd=0,
        )
        self._canvas.place(x=0, y=0, relwidth=1.0, relheight=1.0)
        entry_kwargs = {
            "background": self.colors["surface"],
            "foreground": self.colors["text"],
            "insertbackground": self.colors["mint"],
            "selectbackground": self.colors["selection"],
            "selectforeground": self.colors["white"],
            "disabledbackground": self.colors["panel"],
            "disabledforeground": self.colors["subtle"],
            "relief": "flat",
            "borderwidth": 0,
            "highlightthickness": 0,
            "font": font,
            "state": state,
        }
        if textvariable is not None:
            entry_kwargs["textvariable"] = textvariable
        if show is not None:
            entry_kwargs["show"] = show
        self._entry = tk.Entry(self, **entry_kwargs)
        self._entry.bind("<FocusIn>", self._on_focus_in, add="+")
        self._entry.bind("<FocusOut>", self._on_focus_out, add="+")
        self._canvas.bind("<Button-1>", lambda _event: self._entry.focus_set(), add="+")
        super().bind("<Configure>", self._on_configure, add="+")
        self._place_entry()
        self._redraw()

    def _place_entry(self) -> None:
        w = self._last_w if self._last_w > 1 else max(1, self.winfo_reqwidth())
        h = self._last_h if self._last_h > 1 else max(1, self.winfo_reqheight())
        inset_x = min(13, max(2, w // 4))
        inset_y = 4
        ew = max(1, w - 2 * inset_x)
        eh = max(1, h - 2 * inset_y)
        self._entry.place(x=inset_x, y=inset_y, width=ew, height=eh)

    def _on_configure(self, event) -> None:
        self._last_w = max(1, int(event.width))
        self._last_h = max(1, int(event.height))
        self._place_entry()
        self._redraw()

    def _on_focus_in(self, _event=None) -> None:
        self._focused = True
        self._redraw()

    def _on_focus_out(self, _event=None) -> None:
        self._focused = False
        self._redraw()

    def _redraw(self) -> None:
        w = self._last_w if self._last_w > 1 else max(1, self.winfo_width())
        h = self._last_h if self._last_h > 1 else max(1, self.winfo_height())
        self._canvas.delete("all")
        outline = self.colors["mint"] if self._focused else self.colors["border"]
        border_width = 2.0 if self._focused else 1.0
        params = {
            "width": w,
            "height": h,
            "radius": self._radius,
            "fill": self.colors["surface"],
            "outline": outline,
            "outline_width": border_width,
            "margins": (0.5, 0.5, 0.5, 0.5),
            "shift": 0.0,
            "top_light": 0.015,
            "bottom_dark": 0.03,
            "shadow_alpha": 0,
            "highlight_alpha": 0,
            "dark_edge_alpha": 18,
            "focus_color": "",
            "focus_ring": False,
            "draw_body": True,
        }
        key, photo = _rounded_photo(self, **params)
        self._render_key = key
        if photo is not None:
            bg_id = self._canvas.create_image(0, 0, image=photo, anchor="nw", tags=("cw_entry_border",))
        else:
            bg_id = draw_rounded_rect(
                self._canvas, 1, 1, w - 1, h - 1, fill=self.colors["surface"],
                radius=self._radius, outline=outline, width=int(border_width),
                tags=("cw_entry_border",),
            )
        self._canvas.tag_lower(bg_id)

    def has_focus(self) -> bool:
        try:
            return self.focus_get() is self._entry
        except (tk.TclError, KeyError):
            return self._focused

    def get(self):
        return self._entry.get()

    def delete(self, first, last=None):
        return self._entry.delete(first, last)

    def insert(self, index, text):
        return self._entry.insert(index, text)

    def bind(self, sequence=None, func=None, add=None):
        if func is None:
            return self._entry.bind(sequence)
        return self._entry.bind(sequence, func, add=add)

    def unbind(self, sequence, funcid=None):
        return self._entry.unbind(sequence, funcid)

    def focus_set(self):
        return self._entry.focus_set()

    def focus_force(self):
        return self._entry.focus_force()

    def event_generate(self, sequence, **kwargs):
        return self._entry.event_generate(sequence, **kwargs)

    def configure(self, cnf=None, **kwargs):
        if isinstance(cnf, dict):
            kwargs = {**cnf, **kwargs}
        entry_keys = {
            "state", "show", "validate", "validatecommand", "vcmd", "invcmd",
            "exportselection", "justify", "readonlybackground", "insertwidth",
        }
        entry_kwargs = {key: kwargs.pop(key) for key in list(kwargs) if key in entry_keys}
        if entry_kwargs:
            self._entry.configure(**entry_kwargs)
        if kwargs:
            result = tk.Frame.configure(self, **kwargs)
        else:
            result = None
        if "height" in kwargs or "width" in kwargs:
            self._place_entry()
            self._redraw()
        return result

    config = configure

    def cget(self, key):
        name = str(key)
        if name == "state":
            return self._entry.cget("state")
        return tk.Frame.cget(self, key)

    def __getattr__(self, name):
        entry = self.__dict__.get("_entry")
        if entry is not None and hasattr(entry, name):
            return getattr(entry, name)
        raise AttributeError(name)
