# coding: utf-8
"""最近输出页面：圆角卡片列表、整条复制、搜索、滚轮与轻量自动刷新。

只通过 ``core.output_history.list_outputs`` / ``clear_outputs`` 读取和清空记录，
绝不从运行日志、录音或其它文件猜测输出内容。
"""

from __future__ import annotations

import math
import time
import tkinter as tk
from tkinter import messagebox
from typing import Any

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


RECENT_LIMIT = 500
REFRESH_INTERVAL_MS = 2000
COPY_FEEDBACK_MS = 1400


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

        self.body_font = self._font(10)
        self.small_font = self._font(9)
        self.bold_small_font = self._font(9, "bold")
        self.title_font = self._font(12, "bold")
        self.detail_font = self._font(9)

        self._build_ui()

    @staticmethod
    def _fallback_font(size: int, weight: str = "normal") -> tuple:
        return font_spec("Microsoft YaHei UI", size, weight)

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        colors = self.colors
        toolbar = tk.Frame(self, background=colors["background"])
        toolbar.pack(fill="x", pady=(0, 10))
        self.toolbar = toolbar

        self.search_var = tk.StringVar()
        self.search_entry = RoundedEntry(
            toolbar, textvariable=self.search_var, colors=colors,
            outer_bg=colors["background"], font=self.body_font,
            radius=RADIUS_FIELD, height=34,
        )
        self.search_entry.pack(side="left", fill="x", expand=True)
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

        self.list_card = RoundedPanel(
            self, colors=colors, fill="panel", outline="border",
            outer_bg=colors["background"], radius=RADIUS_CARD, padding=(10, 10),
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
            "activebackground": colors["hover"],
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

    def _update_toolbar(self) -> None:
        query = self.search_var.get().strip()
        if self._load_error:
            count_text = "读取失败"
            count_color = self.colors["danger"]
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

    def _copy_button_colors(self, item_id: str) -> tuple[str, str, str, str]:
        colors = self.colors
        if item_id in self._copied_feedback:
            return colors["mint"], colors["ink"], "", "已复制"
        if item_id == self._hovered_copy_id:
            return colors["mint_hover"], colors["ink"], "", "复制"
        return colors["mint_bg"], colors["mint_text"], colors["border_strong"], "复制"

    def _refresh_copy_button(self, item_id: str) -> None:
        data = self._button_items.get(item_id)
        if not data:
            return
        fill, fg, outline, label = self._copy_button_colors(item_id)
        try:
            self.canvas.itemconfigure(data["bg"], fill=fill, outline=outline)
            self.canvas.itemconfigure(data["text"], text=label, fill=fg)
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

        side_margin = 6
        gap = 10
        inner_pad_x = 14
        top_pad = 10
        bottom_pad = 12
        header_h = 28
        copy_w = 70
        copy_h = 26

        y = 4.0
        card_x1 = float(side_margin)
        card_x2 = float(max(side_margin + 80, width - side_margin))
        text_width = max(60, int(card_x2 - card_x1 - 2 * inner_pad_x))

        for index, item in enumerate(self.filtered_items):
            item_id = item["id"]
            text_value = item.get("text", "")
            display_text = text_value if text_value != "" else "（空输出）"
            any_text = display_text or " "
            canvas_x = card_x1 + inner_pad_x
            time_y = y + top_pad + header_h / 2

            text_id = canvas.create_text(
                canvas_x, y + top_pad + header_h + 6,
                text=any_text, fill=colors["text"], font=self.body_font,
                anchor="nw", justify="left", width=text_width,
                tags=("cw_recent_text",),
            )
            bbox = canvas.bbox(text_id) or (canvas_x, y, canvas_x, y + 18)
            text_height = max(1.0, float(bbox[3] - bbox[1]))
            card_h = top_pad + header_h + 6 + text_height + bottom_pad
            card_y1 = y
            card_y2 = y + card_h

            bg_id = draw_rounded_rect(
                canvas, card_x1, card_y1, card_x2, card_y2,
                fill=colors["surface"], radius=RADIUS_CONTROL,
                outline=colors["border"], width=1,
                tags=("cw_recent_card",),
            )
            canvas.tag_lower(bg_id, text_id)

            time_text = format_output_time(item.get("created_at", 0.0))
            canvas.create_text(
                canvas_x, time_y, text=time_text, fill=colors["muted"],
                font=self.small_font, anchor="w", tags=("cw_recent_time",),
            )
            if item_id in self._copied_feedback:
                btn_fill, btn_fg, btn_outline, btn_label = (
                    colors["mint"], colors["ink"], "", "已复制",
                )
            else:
                btn_fill, btn_fg, btn_outline, btn_label = (
                    colors["mint_bg"], colors["mint_text"], colors["border_strong"], "复制",
                )
            btn_x2 = card_x2 - inner_pad_x
            btn_x1 = btn_x2 - copy_w
            btn_y1 = y + top_pad
            btn_y2 = btn_y1 + copy_h
            btn_bg_id = draw_rounded_rect(
                canvas, btn_x1, btn_y1, btn_x2, btn_y2,
                fill=btn_fill, radius=copy_h / 2,
                outline=btn_outline, width=1,
                tags=("cw_recent_copy_btn",),
            )
            btn_text_id = canvas.create_text(
                (btn_x1 + btn_x2) / 2, (btn_y1 + btn_y2) / 2,
                text=btn_label, fill=btn_fg, font=self.bold_small_font,
                anchor="center", tags=("cw_recent_copy_text",),
            )
            self._button_items[item_id] = {
                "bg": btn_bg_id,
                "text": btn_text_id,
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
        icon_fill = colors["danger_bg"] if kind == "error" else colors["mint_bg"]
        icon_outline = colors["danger"] if kind == "error" else colors["border_strong"]
        icon_accent = colors["danger"] if kind == "error" else colors["mint"]
        draw_rounded_rect(
            canvas, icon_x1, icon_y1, icon_x2, icon_y2,
            fill=icon_fill, radius=18, outline=icon_outline, width=1,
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
