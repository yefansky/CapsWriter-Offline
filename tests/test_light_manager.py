# coding: utf-8
"""浅色界面回归：ttk 样式、品牌图标、标题层级与浅底清晰度。"""

from __future__ import annotations

import tkinter as tk
import tkinter.font as tkfont
from contextlib import ExitStack
from tkinter import ttk
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from PIL import Image

import cw_history_ui as history_ui
import cw_ui
import start_manager as sm

LIGHT_PALETTE = {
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


def _spacing_pair(value):
    if isinstance(value, (tuple, list)):
        return tuple(int(part) for part in value)
    text = str(value).strip()
    if text.startswith("(") and text.endswith(")"):
        text = text[1:-1]
    parts = [part.strip() for part in text.split(",") if part.strip()]
    numbers = tuple(int(part.strip("'\"")) for part in parts)
    return numbers if len(numbers) > 1 else (numbers[0], numbers[0])


class LightPaletteUnitTests(TestCase):
    def test_readable_foreground_switches_between_dark_text_and_white(self):
        colors = dict(LIGHT_PALETTE)
        self.assertEqual(sm.readable_foreground(colors["surface"], colors), colors["text"])
        self.assertEqual(sm.readable_foreground(colors["hover"], colors), colors["text"])
        self.assertEqual(sm.readable_foreground(colors["selection"], colors), colors["white"])
        self.assertEqual(sm.readable_foreground(colors["mint"], colors), colors["ink"])
        self.assertEqual(sm.readable_foreground("not-a-color", colors), colors["white"])


class LightManagerUiTests(TestCase):
    def setUp(self):
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)
        self.brand_image = Image.new("RGBA", (64, 64), (113, 81, 217, 255))
        self.load_tray_image = None
        self._install_light_environment()
        self.app = self._create_manager()
        self.addCleanup(self._destroy_app)

    def _install_light_environment(self):
        info = SimpleNamespace(update_enabled=False, tag="test")
        patches = [
            patch.object(cw_ui, "PALETTE", LIGHT_PALETTE),
            patch("core.app_icon.apply_tk_icon", return_value=True),
            patch("core.app_icon.set_windows_taskbar_icon", return_value=True),
            patch("core.app_icon.load_tray_image", side_effect=self._load_tray_image),
            patch.object(sm, "read_lines", return_value=[]),
            patch.object(sm, "write_lines"),
            patch.object(sm.CapsWriterManager, "_read_hotword_document", lambda self, _path: ""),
            patch.object(sm.CapsWriterManager, "_write_hotword_document"),
            patch.object(sm, "read_rule_rows", return_value=([], [])),
            patch.object(sm, "write_rule_rows"),
            patch.object(sm, "load_settings", return_value={"shortcuts": []}),
            patch.object(sm, "save_settings"),
            patch.object(sm, "is_startup_enabled", return_value=False),
            patch.object(sm, "load_release_info", return_value=info),
            patch.object(sm, "is_installed", return_value=False),
            patch.object(sm, "preferred_input_device", return_value=None),
            patch.object(sm.CapsWriterManager, "start_engine", lambda self: None),
            patch.object(sm.CapsWriterManager, "_start_tray", lambda self: None),
            patch.object(sm.CapsWriterManager, "_schedule_log_refresh", lambda self, delay_ms=1000: None),
            patch.object(sm.CapsWriterManager, "after", lambda self, ms, callback=None, *args: None),
            patch.object(history_ui, "load_outputs", return_value=[]),
            patch.object(history_ui, "clear_outputs"),
        ]
        for patcher in patches:
            self._stack.enter_context(patcher)

    def _load_tray_image(self):
        if self.load_tray_image is not None:
            return self.load_tray_image()
        return self.brand_image.copy()

    def _create_manager(self):
        app = sm.CapsWriterManager()
        app.withdraw()
        return app

    def _destroy_app(self):
        try:
            self.app.update_idletasks()
            self.app.withdraw()
            self.app.destroy()
        except tk.TclError:
            pass

    def _map_app(self, geometry: str = "860x560+10+10"):
        self.app.geometry(geometry)
        self.app.deiconify()
        self.app.update()

    def test_theme_includes_light_clear_hover_selected_log_and_list_styles(self):
        colors = self.app.colors
        for key, value in LIGHT_PALETTE.items():
            self.assertEqual(colors[key], value, key)

        style = ttk.Style(self.app)
        self.assertEqual(style.lookup("TLabel", "background"), colors["background"])
        self.assertEqual(style.lookup("TLabel", "foreground"), colors["text"])
        self.assertEqual(style.lookup("Treeview", "background"), colors["surface"])
        self.assertEqual(style.lookup("Treeview", "fieldbackground"), colors["surface"])
        self.assertEqual(style.lookup("Treeview", "foreground"), colors["text"])
        self.assertEqual(style.lookup("Treeview", "background", ("selected",)), colors["selection"])
        self.assertEqual(style.lookup("Treeview", "foreground", ("selected",)), colors["white"])
        self.assertEqual(style.lookup("Flat.Treeview", "background"), colors["surface"])
        self.assertEqual(style.lookup("Flat.Treeview", "foreground", ("selected",)), colors["white"])
        self.assertEqual(style.lookup("Treeview.Heading", "background", ("active",)), colors["hover"])
        self.assertEqual(style.lookup("Treeview.Heading", "foreground", ("active",)), colors["text"])
        self.assertEqual(style.lookup("Flat.Treeview.Heading", "foreground", ("active",)), colors["text"])

        self.assertEqual(style.lookup("TButton", "background", ("active",)), colors["hover"])
        self.assertEqual(style.lookup("TButton", "foreground", ("active",)), colors["text"])
        self.assertEqual(style.lookup("Card.TButton", "background", ("active",)), colors["hover"])
        self.assertEqual(style.lookup("Card.TButton", "foreground", ("active",)), colors["text"])
        self.assertEqual(style.lookup("Accent.TButton", "background", ("active",)), colors["mint_hover"])
        self.assertEqual(style.lookup("Accent.TButton", "background", ("pressed",)), colors["mint_pressed"])
        self.assertEqual(style.lookup("InputEnabled.TButton", "background", ("active",)), colors["mint_hover"])
        self.assertEqual(style.lookup("InputPaused.TButton", "foreground", ("active",)), colors["ink"])
        self.assertEqual(style.lookup("InputPaused.TButton", "foreground", ("pressed",)), colors["ink"])
        self.assertEqual(style.lookup("QuickSuccess.TLabel", "background"), colors["success_bg"])
        self.assertEqual(style.lookup("QuickSuccess.TLabel", "foreground"), colors["success"])
        self.assertEqual(style.lookup("MicOnline.TLabel", "background"), colors["success_bg"])
        self.assertEqual(style.lookup("MicOnline.TLabel", "foreground"), colors["success"])
        self.assertEqual(self.app.mic_status.cget("background"), colors["success_bg"])

        self.assertEqual(style.lookup("TEntry", "fieldbackground"), colors["surface"])
        self.assertEqual(style.lookup("TCombobox", "fieldbackground", ("readonly",)), colors["surface"])
        self.assertEqual(style.lookup("TCombobox", "selectforeground", ("readonly",)), colors["white"])
        self.assertEqual(style.lookup("TNotebook.Tab", "background", ("selected",)), colors["surface"])
        self.assertEqual(style.lookup("TNotebook.Tab", "foreground", ("selected",)), colors["text"])
        self.assertEqual(style.lookup("TScrollbar", "background"), colors["border_strong"])
        self.assertEqual(style.lookup("TScrollbar", "troughcolor"), colors["surface"])
        self.assertEqual(style.lookup("TScrollbar", "background", ("active",)), colors["mint"])

        self.assertEqual(self.app.article_text.cget("background"), colors["surface"])
        self.assertEqual(self.app.article_text.cget("selectforeground"), colors["white"])
        self.assertEqual(self.app.candidates.cget("background"), colors["surface"])
        self.assertEqual(self.app.candidates.cget("selectforeground"), colors["white"])
        self.assertEqual(self.app.log_view.cget("background"), colors["log_bg"])
        self.assertEqual(self.app.log_view.cget("selectforeground"), colors["white"])
        self.assertEqual(self.app.log_view.tag_cget("log_section", "foreground"), colors["mint"])
        self.assertEqual(self.app.log_view.tag_cget("log_error", "foreground"), colors["danger"])
        self.assertEqual(self.app.log_view.tag_cget("log_warning", "foreground"), colors["warning"])
        self.assertEqual(self.app.log_view.tag_cget("log_info", "foreground"), colors["mint_text"])
        scrollbars = [
            child for child in self.app.log_view.master.winfo_children()
            if isinstance(child, tk.Scrollbar)
        ]
        self.assertEqual(len(scrollbars), 2)
        for scrollbar in scrollbars:
            self.assertEqual(scrollbar.cget("background"), colors["border_strong"])
            self.assertEqual(scrollbar.cget("troughcolor"), colors["log_bg"])
            self.assertEqual(scrollbar.cget("activebackground"), colors["mint_hover"])

        table = self.app._word_tables["client"]
        self.assertEqual(str(table.tag_configure("cw_hover", "background")), colors["hover"])
        self.assertEqual(str(table.tag_configure("cw_hover", "foreground")), colors["text"])
        self.assertEqual(str(table.tag_configure("cw_alt", "background")), colors["row_alt"])
        self.assertEqual(str(table.tag_configure("cw_alt", "foreground")), colors["text"])

    def test_brand_icon_title_hierarchy_spacing_and_860_layout_are_preserved(self):
        colors = self.app.colors
        style = ttk.Style(self.app)
        page_font = tkfont.Font(root=self.app, font=style.lookup("PageTitle.TLabel", "font"))
        card_font = tkfont.Font(root=self.app, font=style.lookup("CardTitle.TLabel", "font"))
        body_font = tkfont.Font(root=self.app, font=style.lookup("TLabel", "font"))
        self.assertTrue(16 <= int(page_font.actual("size")) <= 18)
        self.assertTrue(16 <= int(card_font.actual("size")) <= 18)
        self.assertEqual(page_font.actual("weight"), "bold")
        self.assertEqual(card_font.actual("weight"), "bold")
        self.assertGreater(int(page_font.actual("size")), int(body_font.actual("size")))
        self.assertGreater(int(card_font.actual("size")), int(body_font.actual("size")))

        # option_add("*Font") 会覆盖 ttk.Label 的样式字体，页面标题必须显式指定 font，
        # 否则实际渲染退化成 10 号普通正文。
        heading_font = tkfont.Font(root=self.app, font=self.app.page_heading.cget("font"))
        self.assertEqual(int(heading_font.actual("size")), 16)
        self.assertEqual(heading_font.actual("weight"), "bold")
        self.assertGreaterEqual(int(heading_font.metrics("linespace")), 21)

        self.assertEqual(self.app.brand_label.cget("text"), "本地语音")
        self.assertEqual(self.app.brand_label.cget("foreground"), colors["text"])
        icon_image = self.app._brand_icon_image
        self.assertIsNotNone(icon_image)
        self.assertEqual((icon_image.width(), icon_image.height()), (sm.BRAND_ICON_SIZE, sm.BRAND_ICON_SIZE))
        self.assertEqual(sm.BRAND_ICON_SIZE, 26)
        self.assertEqual(int(self.app._brand_icon.cget("width")), 26)
        self.assertEqual(int(self.app._brand_icon.cget("height")), 26)
        self.assertTrue(self.app._brand_icon.cget("image"))

        brand_info = self.app._brand_row.pack_info()
        self.assertGreaterEqual(_spacing_pair(brand_info["padx"])[0], 10)
        self.assertGreaterEqual(_spacing_pair(brand_info["pady"])[0], 14)
        for row in self.app._nav_rows.values():
            self.assertGreaterEqual(_spacing_pair(row.pack_info()["pady"])[0], 2)
        header_padding = tuple(int(str(part)) for part in self.app._header.cget("padding"))
        self.assertEqual(header_padding, (12, 12))
        status_grid = self.app._status_strip.grid_info()
        self.assertGreaterEqual(_spacing_pair(status_grid["pady"])[0], 10)
        self.assertEqual(_spacing_pair(self.app._restart_button.pack_info()["padx"]), (0, 10))

        self._map_app("860x560+10+10")
        self.assertEqual(self.app.geometry().split("+")[0], "860x560")
        self.assertEqual((self.app.winfo_width(), self.app.winfo_height()), (860, 560))
        self.assertEqual(self.app._layout_mode, "compact")
        self.assertEqual(self.app.minsize(), (720, 560))
        self.assertEqual(
            list(self.app._nav_buttons.keys()),
            ["recent", "words", "shortcuts", "mappings", "logs", "system"],
        )
        self.assertEqual(self.app._nav_buttons["recent"].cget("background"), colors["mint_bg"])
        self.assertEqual(self.app._nav_buttons["recent"].cget("foreground"), colors["mint_text"])
        self.app._set_nav_hover("logs")
        self.assertEqual(self.app._nav_buttons["logs"].cget("background"), colors["hover"])
        self.assertEqual(self.app._nav_buttons["logs"].cget("foreground"), colors["text"])
        self.app._set_nav_hover(None)
        self.assertEqual(int(self.app._word_tables["client"].cget("height")), 4)

        self.app._show_page("logs")
        self.assertEqual(self.app.page_heading.cget("text"), "运行日志")
        self.assertEqual(self.app._current_page, "logs")
        self.assertTrue(callable(getattr(self.app, "_handle_input_silent", None)))
        self.assertTrue(callable(getattr(self.app, "_handle_input_signal", None)))

    def test_brand_icon_falls_back_without_breaking_shell(self):
        with patch("core.app_icon.load_tray_image", return_value=None):
            self.assertIsNone(self.app._load_brand_icon_photo())
        self.assertEqual(self.app.brand_label.cget("text"), "本地语音")


if __name__ == "__main__":
    import unittest

    unittest.main()
