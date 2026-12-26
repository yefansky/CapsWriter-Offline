# coding: utf-8
"""CapsWriter 音频控制台界面回归测试；全部使用假数据，不读取个人配置、热词或日志。"""

from __future__ import annotations

import time
import tkinter as tk
from tkinter import ttk
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import cw_ui
import start_manager as sm
from cw_ui import (
    FONT_CANDIDATES,
    HAS_PILLOW,
    HOTWORD_FILE_HEADER,
    PALETTE,
    RoundedButton,
    RoundedEntry,
    RoundedLabel,
    RoundedPanel,
    STATUS_STYLES,
    append_hotword_entry,
    append_hotword_entries,
    layout_mode,
    normalize_common_word,
    page_padding,
    parse_hotword_entries,
    parse_quick_add_input,
    remove_hotword_entries,
    remove_hotword_entries_at_indexes,
    remove_hotword_entry,
    replace_hotword_entry_at_index,
    replace_hotword_target,
    restore_hotword_lines,
    select_font_family,
    sidebar_width,
    split_new_hotword_entries,
    validate_common_word,
)


def _relative_luminance(color: str) -> float:
    text = color.lstrip("#")
    values = [int(text[index:index + 2], 16) / 255.0 for index in (0, 2, 4)]

    def linear(channel: float) -> float:
        return channel / 12.92 if channel <= 0.04045 else ((channel + 0.055) / 1.055) ** 2.4

    red, green, blue = (linear(value) for value in values)
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def _contrast_ratio(foreground: str, background: str) -> float:
    lighter, darker = sorted(
        (_relative_luminance(foreground), _relative_luminance(background)), reverse=True,
    )
    return (lighter + 0.05) / (darker + 0.05)


class CwUiHelperTests(TestCase):
    def test_palette_is_light_purple_theme_with_readable_rest_hover_and_status_contrast(self):
        expected = {
            "background": "#F8F7FB",
            "sidebar": "#F1EFF8",
            "panel": "#F8F7FB",
            "surface": "#FFFFFF",
            "surface_alt": "#F1EFF7",
            "text": "#292638",
            "muted": "#656176",
            "subtle": "#777187",
            "border": "#E5E1ED",
            "mint": "#7151D9",
            "mint_hover": "#6444CC",
            "mint_pressed": "#5638B4",
            "mint_bg": "#E8E2FD",
            "mint_text": "#5736B3",
            "ink": "#FFFFFF",
            "success": "#167456",
            "success_bg": "#E7F7EF",
        }
        for key, value in expected.items():
            self.assertEqual(PALETTE[key], value, key)
        self.assertIn("danger", PALETTE)
        self.assertIn("danger_bg", PALETTE)
        # 浅色主题：背景与日志底都应是高明度浅底。
        self.assertGreater(_relative_luminance(PALETTE["background"]), 0.85)
        self.assertGreater(_relative_luminance(PALETTE["log_bg"]), 0.9)
        self.assertNotEqual(PALETTE["text"], PALETTE["surface"])

        # 所有按钮变体、导航和状态标签在静止、悬停、按压与选中态都必须可读。
        contrast_pairs = [
            ("主按钮静止", PALETTE["ink"], PALETTE["mint"]),
            ("主按钮悬停", PALETTE["ink"], PALETTE["mint_hover"]),
            ("主按钮按压", PALETTE["ink"], PALETTE["mint_pressed"]),
            ("次按钮静止", PALETTE["text"], PALETTE["surface"]),
            ("次按钮悬停", PALETTE["text"], PALETTE["hover"]),
            ("次按钮按压", PALETTE["text"], PALETTE["surface_alt"]),
            ("幽灵按钮静止", PALETTE["muted"], PALETTE["background"]),
            ("幽灵按钮悬停", PALETTE["text"], PALETTE["hover"]),
            ("折叠按钮静止", PALETTE["mint_text"], PALETTE["background"]),
            ("折叠按钮悬停", PALETTE["mint_pressed"], PALETTE["hover"]),
            ("危险按钮静止", PALETTE["danger"], PALETTE["surface"]),
            ("危险按钮悬停文字", PALETTE["danger_hover"], PALETTE["danger_bg"]),
            ("危险按钮按压", PALETTE["ink"], PALETTE["danger_pressed"]),
            ("暂停按钮静止", PALETTE["danger"], PALETTE["danger_bg"]),
            ("暂停按钮悬停", PALETTE["ink"], PALETTE["danger"]),
            ("暂停按钮按压", PALETTE["ink"], PALETTE["danger_pressed"]),
            ("导航静止", PALETTE["muted"], PALETTE["sidebar"]),
            ("导航悬停", PALETTE["text"], PALETTE["hover"]),
            ("导航选中", PALETTE["mint_text"], PALETTE["mint_bg"]),
            ("在线状态", PALETTE["success"], PALETTE["success_bg"]),
            ("离线状态", PALETTE["danger"], PALETTE["danger_bg"]),
            ("引擎状态", PALETTE["text"], PALETTE["surface"]),
            ("日志文字", PALETTE["text"], PALETTE["log_bg"]),
            ("占位文字", PALETTE["subtle"], PALETTE["surface"]),
        ]
        for label, foreground, background in contrast_pairs:
            self.assertGreaterEqual(
                _contrast_ratio(foreground, background), 4.5,
                f"{label}: {foreground} on {background}",
            )
        # 禁用态文字保持可辨识，但允许低于正文对比度。
        self.assertGreaterEqual(
            _contrast_ratio(PALETTE["subtle"], PALETTE["surface_alt"]), 3.0,
        )
        self.assertEqual(STATUS_STYLES["MicOnline.TLabel"], ("success_bg", "success", "success"))

    def test_responsive_breakpoints_and_narrow_sidebar(self):
        self.assertEqual(layout_mode(0), "wide")
        self.assertEqual(layout_mode(720), "narrow")
        self.assertEqual(layout_mode(900), "compact")
        self.assertEqual(layout_mode(1060), "wide")
        self.assertLess(sidebar_width("wide"), 200)
        self.assertLess(sidebar_width("narrow"), sidebar_width("compact"))
        self.assertGreater(page_padding("wide")[0], page_padding("narrow")[0])

    def test_font_selection_prefers_chinese_capable_family_with_fallback(self):
        self.assertEqual(select_font_family(["Segoe UI", "Microsoft YaHei UI"]), "Microsoft YaHei UI")
        self.assertEqual(select_font_family(["Consolas"]), FONT_CANDIDATES[-1])

    def test_quick_add_validation_only_accepts_new_correct_word(self):
        self.assertEqual(normalize_common_word("  正确词  "), "正确词")
        self.assertIn("请输入正确词", validate_common_word("", ["已有词"]))
        self.assertIn("已在常用词中", validate_common_word("已有词", ["已有词 | 别名"]))
        self.assertIsNone(validate_common_word("新词", ["已有词 | 别名"]))

    def test_hotword_document_helpers_preserve_comments_and_only_remove_exact_added_line(self):
        raw = "# 注释\n已有词 | 别名\n\n# 尾部\n"
        appended = append_hotword_entry(raw, "新词")
        self.assertIn("# 注释", appended)
        self.assertIn("已有词 | 别名", appended)
        self.assertIn("# 尾部", appended)
        self.assertEqual(parse_hotword_entries(appended), ["已有词 | 别名", "新词"])

        edited = appended.replace("已有词 | 别名", "已有词 | 别名2") + "后续词\n"
        removed, ok = remove_hotword_entry(edited, "新词")
        self.assertTrue(ok)
        self.assertNotIn("\n新词\n", removed)
        self.assertIn("已有词 | 别名2", removed)
        self.assertIn("# 尾部", removed)
        self.assertIn("后续词", removed)
        untouched, ok = remove_hotword_entry(removed, "新词")
        self.assertFalse(ok)
        self.assertEqual(untouched, removed)

    def test_multiline_helpers_dedupe_batch_and_preserve_format_on_edit_delete_undo(self):
        raw = "# 注释\r\n已有词 | 别名一 | 别名二\r\n\r\n# 尾部\r\n"
        entries = parse_quick_add_input(" 新词一 \n新词二\n已有词\n新词一\n\n# 忽略")
        self.assertEqual(entries, ["新词一", "新词二", "已有词", "新词一"])
        added, duplicates = split_new_hotword_entries(entries, parse_hotword_entries(raw))
        self.assertEqual(added, ["新词一", "新词二"])
        self.assertEqual(duplicates, ["已有词", "新词一"])
        appended = append_hotword_entries(raw, added)
        self.assertIn("\r\n", appended)
        self.assertNotIn("\n", appended.replace("\r\n", ""))
        self.assertIn("# 注释\r\n已有词 | 别名一 | 别名二\r\n\r\n# 尾部\r\n", appended)
        self.assertEqual(parse_hotword_entries(appended), ["已有词 | 别名一 | 别名二", "新词一", "新词二"])

        removed_doc, removed = remove_hotword_entries(appended, added)
        self.assertEqual(removed, ["新词一", "新词二"])
        self.assertEqual(removed_doc, raw)

        edited, ok = replace_hotword_entry_at_index(appended, 0, "新目标 | 别名一 | 别名二")
        self.assertTrue(ok)
        self.assertIn("\r\n新目标 | 别名一 | 别名二\r\n", edited)
        self.assertEqual(replace_hotword_target("已有词 | 别名一 | 别名二", "新目标"), "新目标 | 别名一 | 别名二")
        self.assertEqual(replace_hotword_target("已有词|别名", "新目标"), "新目标|别名")

        deleted_doc, records = remove_hotword_entries_at_indexes(appended, [0, 2])
        self.assertEqual(parse_hotword_entries(deleted_doc), ["新词一"])
        restored_doc, restored = restore_hotword_lines(deleted_doc, records)
        self.assertEqual(len(restored), 2)
        self.assertEqual(parse_hotword_entries(restored_doc), parse_hotword_entries(appended))
        self.assertIn("# 注释", restored_doc)
        self.assertIn("# 尾部", restored_doc)


class PillowVisualContractTests(TestCase):
    def setUp(self):
        self.assertTrue(HAS_PILLOW, "视觉契约需要 Pillow 抗锯齿渲染")
        self.root = tk.Tk()
        self.root.geometry("460x320+20+20")
        self.addCleanup(self._destroy_root)
        self.root.update_idletasks()

    def _destroy_root(self):
        try:
            self.root.update_idletasks()
            self.root.destroy()
        except tk.TclError:
            pass

    @staticmethod
    def _params(render_key):
        return dict(render_key[1])

    def test_rounded_button_image_gradient_shadow_press_focus_and_disabled_feedback(self):
        calls = []
        button = RoundedButton(
            self.root, text="保存", command=lambda: calls.append("ok"),
            variant="accent", padx=14, pady=8,
        )
        button.pack(pady=8)
        self.root.update()
        bg_items = button.find_withtag("cw_button_bg")
        self.assertTrue(bg_items)
        self.assertEqual(button.type(bg_items[0]), "image")
        text_items = button.find_withtag("cw_button_text")
        self.assertEqual(button.itemcget(text_items[0], "text"), "保存")
        self.assertEqual(button.cget("background"), PALETTE["mint"])
        self.assertEqual(button.cget("foreground"), PALETTE["ink"])
        self.assertTrue(button._photo_cache)
        self.assertIn(str(button._photo), self.root.tk.call("image", "names"))

        normal_key = button._render_key
        normal = self._params(normal_key)
        button._on_enter()
        hover_key = button._render_key
        hover = self._params(hover_key)
        self.assertNotEqual(hover_key, normal_key)
        self.assertEqual(hover["fill"], PALETTE["mint_hover"])
        self.assertEqual(hover["shift"], 0.0)
        self.assertGreater(hover["shadow_alpha"], 0)
        self.assertNotEqual(hover["top_light"], normal["top_light"])

        button._on_press()
        press_key = button._render_key
        press = self._params(press_key)
        self.assertNotEqual(press_key, hover_key)
        self.assertEqual(press["shift"], 1.0)
        self.assertLess(press["shadow_alpha"], hover["shadow_alpha"])
        self.assertLess(press["shadow_blur"], hover["shadow_blur"])
        self.assertGreater(press["dark_edge_alpha"], 0)
        self.assertGreater(press["highlight_alpha"] if press["highlight_alpha"] else hover["highlight_alpha"], 0)
        button._on_release(SimpleNamespace(x=-1, y=-1))
        button._on_leave()
        self.assertEqual(calls, [])

        rest_key = button._render_key
        button._on_focus_in()
        focus_key = button._render_key
        focus = self._params(focus_key)
        self.assertNotEqual(focus_key, rest_key)
        self.assertTrue(focus["focus_ring"])
        self.assertEqual(focus["focus_color"], PALETTE["mint_pressed"])
        button._on_focus_out()

        button.configure(state="disabled")
        disabled = self._params(button._render_key)
        self.assertEqual(disabled["fill"], PALETTE["surface_alt"])
        self.assertEqual(disabled["shadow_alpha"], 0)
        self.assertFalse(disabled["focus_ring"])
        button.configure(state="normal")
        button.invoke()
        self.assertEqual(calls, ["ok"])

    def test_secondary_and_danger_buttons_float_with_white_and_berry_variants(self):
        card = RoundedButton(self.root, text="添加", variant="card")
        danger = RoundedButton(self.root, text="删除选中", variant="danger")
        card.pack()
        danger.pack()
        self.root.update()
        self.assertEqual(card.cget("background"), PALETTE["surface"])
        self.assertEqual(self._params(card._render_key)["fill"], PALETTE["surface"])
        self.assertGreater(self._params(card._render_key)["shadow_alpha"], 0)
        self.assertEqual(danger.cget("foreground"), PALETTE["danger"])
        card._on_enter()
        self.assertEqual(self._params(card._render_key)["fill"], PALETTE["hover"])
        danger._on_enter()
        danger_hover = self._params(danger._render_key)
        self.assertEqual(danger_hover["fill"], PALETTE["danger_bg"])
        danger._on_press()
        danger_press = self._params(danger._render_key)
        self.assertEqual(danger_press["fill"], PALETTE["danger_pressed"])
        self.assertEqual(danger_press["shift"], 1.0)

    def test_nav_buttons_render_six_handdrawn_linear_icons_and_keep_labels(self):
        labels = {
            "recent": "最近输出",
            "words": "常用词",
            "shortcuts": "快捷键",
            "mappings": "转换词",
            "logs": "运行日志",
            "system": "系统设置",
        }
        for icon_name, label in labels.items():
            button = RoundedButton(
                self.root, text=label, variant="nav", align="w", padx=12, pady=9,
            )
            button.pack(fill="x")
            self.root.update()
            self.assertEqual(button._icon_name, icon_name)
            self.assertEqual(button.cget("text"), label)
            icon_items = button.find_withtag("cw_nav_icon")
            self.assertTrue(icon_items, label)
            self.assertEqual(button.type(icon_items[0]), "image")
            self.assertEqual(button._outline, "")
            button.destroy()

    def test_rounded_label_entry_panel_are_cached_images_and_success_status_uses_green_pair(self):
        label = RoundedLabel(
            self.root, text="麦克风：在线", style="MicOnline.TLabel",
            outer_bg=PALETTE["panel"],
        )
        label.pack(fill="x")
        entry = RoundedEntry(
            self.root, colors=PALETTE, outer_bg=PALETTE["background"], width=220, height=36,
        )
        entry.pack(pady=6)
        panel = RoundedPanel(
            self.root, colors=PALETTE, outer_bg=PALETTE["background"],
            fill="panel", outline="border",
        )
        panel.pack(fill="both", expand=True)
        self.root.update()

        self.assertEqual(label.cget("background"), PALETTE["success_bg"])
        self.assertEqual(label.cget("foreground"), PALETTE["success"])
        status_bg = label.find_withtag("cw_status_bg")
        self.assertTrue(status_bg)
        self.assertEqual(label.type(status_bg[0]), "image")
        status_text = label.find_withtag("cw_status_text")
        self.assertEqual(label.itemcget(status_text[0], "text"), "麦克风：在线")
        self.assertTrue(label._photo_cache)

        entry_bg = entry._canvas.find_withtag("cw_entry_border")
        self.assertTrue(entry_bg)
        self.assertEqual(entry._canvas.type(entry_bg[0]), "image")
        unfocused_key = entry._render_key
        entry._on_focus_in()
        focused = self._params(entry._render_key)
        self.assertNotEqual(entry._render_key, unfocused_key)
        self.assertEqual(focused["outline"], PALETTE["mint"])
        self.assertEqual(focused["outline_width"], 2.0)
        entry._on_focus_out()

        panel_bg = panel._canvas.find_withtag("cw_panel_bg")
        self.assertTrue(panel_bg)
        self.assertEqual(panel._canvas.type(panel_bg[0]), "image")
        self.assertTrue(panel._photo_cache)

    def test_render_image_cache_is_bounded(self):
        self.assertLessEqual(len(cw_ui._IMAGE_CACHE), cw_ui.IMAGE_CACHE_LIMIT)
        with patch.object(cw_ui, "IMAGE_CACHE_LIMIT", 3):
            for index in range(8):
                image = cw_ui._cached_render(
                    ("bounded-test", index),
                    lambda index=index: cw_ui._render_rounded_image(
                        24 + index, 18, fill=PALETTE["surface"], radius=8,
                    ),
                )
                self.assertIsNotNone(image)
            self.assertLessEqual(len(cw_ui._IMAGE_CACHE), 3)
        self.assertLessEqual(len(cw_ui._IMAGE_CACHE), cw_ui.IMAGE_CACHE_LIMIT)


class ManagerUiTestCase(TestCase):
    def setUp(self):
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)
        self.client_words = ["已有词 | 别名"]
        self.hot_doc = HOTWORD_FILE_HEADER + "\n已有词 | 别名\n"
        self.server_words = ["服务词"]
        self.shortcuts = [
            {"key": "caps_lock", "type": "keyboard", "hold_mode": True, "suppress": False, "enabled": True},
        ]
        self.rule_rows = [("原词", "替换")]
        self.rule_preserved = ["# 保留注释"]
        self.writes: list[tuple[Path, list[str], str]] = []
        self.write_failure: OSError | None = None
        self.mic_device = {"index": 3, "name": "测试麦克风", "max_input_channels": 1}
        self._install_fake_io()
        self.app = sm.CapsWriterManager()
        self.app.withdraw()
        self.app.attributes("-alpha", 0.0)
        # 默认页已改为“最近输出”；旧用例显式切到常用词页，继续覆盖原默认页全部行为。
        self.app._show_page("words")
        self.addCleanup(self._destroy_app)

    def _install_fake_io(self):
        def fake_read_lines(path: Path):
            if path == sm.HOT_FILE:
                return list(self.client_words)
            if path == sm.SERVER_HOT_FILE:
                return list(self.server_words)
            raise AssertionError(f"测试不应读取未授权文件：{path}")

        def fake_write_lines(path: Path, values: list[str], header: str):
            if self.write_failure is not None:
                raise self.write_failure
            self.writes.append((path, list(values), header))
            if path == sm.HOT_FILE:
                self.client_words[:] = list(values)
                self.hot_doc = header + "\n" + "\n".join(values) + ("\n" if values else "")
            elif path == sm.SERVER_HOT_FILE:
                self.server_words[:] = list(values)
            else:
                raise AssertionError(f"测试不应写入未授权文件：{path}")

        def fake_read_hotword_document(_manager, path: Path):
            if path == sm.HOT_FILE:
                return self.hot_doc
            raise AssertionError(f"测试不应读取未授权文件：{path}")

        def fake_write_hotword_document(_manager, path: Path, content: str):
            if self.write_failure is not None:
                raise self.write_failure
            if path != sm.HOT_FILE:
                raise AssertionError(f"测试不应写入未授权文件：{path}")
            self.hot_doc = content
            self.client_words[:] = parse_hotword_entries(content)
            self.writes.append((path, list(self.client_words), HOTWORD_FILE_HEADER))

        info = SimpleNamespace(update_enabled=False, tag="test")
        patches = [
            patch.object(sm, "read_lines", side_effect=fake_read_lines),
            patch.object(sm, "write_lines", side_effect=fake_write_lines),
            patch.object(sm.CapsWriterManager, "_read_hotword_document", fake_read_hotword_document),
            patch.object(sm.CapsWriterManager, "_write_hotword_document", fake_write_hotword_document),
            patch.object(sm, "read_rule_rows", side_effect=lambda _path: (list(self.rule_preserved), list(self.rule_rows))),
            patch.object(sm, "write_rule_rows"),
            patch.object(sm, "load_settings", side_effect=lambda: {"shortcuts": [dict(item) for item in self.shortcuts]}),
            patch.object(sm, "save_settings"),
            patch.object(sm, "is_startup_enabled", return_value=False),
            patch.object(sm, "load_release_info", return_value=info),
            patch.object(sm, "is_installed", return_value=False),
            patch.object(sm, "preferred_input_device", side_effect=lambda: dict(self.mic_device)),
            patch.object(sm.CapsWriterManager, "start_engine", lambda self: None),
            patch.object(sm.CapsWriterManager, "_start_tray", lambda self: None),
            patch.object(sm.CapsWriterManager, "_schedule_log_refresh", lambda self, delay_ms=1000: None),
            patch.object(sm.CapsWriterManager, "after", lambda self, ms, callback=None, *args: None),
        ]
        for patcher in patches:
            self._stack.enter_context(patcher)

    def _destroy_app(self):
        try:
            self.app.update_idletasks()
            self.app.withdraw()
            self.app.update_idletasks()
            self.app.destroy()
        except tk.TclError:
            pass

    def _map_app(self, geometry: str = "1060x700+10+10"):
        self.app.geometry(geometry)
        self.app.deiconify()
        self.app.update()

    def test_first_screen_is_common_words_with_real_mic_status_controls_and_quick_add(self):
        self.assertIn("等待输入正确词", self.app.quick_add_feedback.cget("text"))
        self.assertEqual(self.app.page_heading.cget("text"), "常用词  ·  1 条")
        self.assertIn("输入正确写法，回车添加", self.app.quick_word_placeholder.cget("text"))
        self.assertEqual(self.app.quick_word_placeholder.cget("foreground"), PALETTE["subtle"])
        # Qwen 下服务端热词入口隐藏，常用词不再重复放页内标签。
        self.assertNotIn("client", self.app._word_nav_buttons)
        self.assertFalse(self.app._server_word_page_visible)
        self.assertEqual(self.app._word_nav_buttons["server"].winfo_manager(), "")
        self.app._show_word_page("server")
        self.assertEqual(self.app._current_word_page, "client")
        self.assertEqual(self.app._word_pages["client"].winfo_manager(), "pack")
        self.assertEqual(self.app.mic_status.cget("style"), "MicOnline.TLabel")
        self.app.refresh_microphone_status()
        self.assertIn("测试麦克风", self.app.mic_status.cget("text"))
        self.assertEqual(self.app.mic_status.cget("style"), "MicOnline.TLabel")
        self._map_app()
        self.assertEqual(self.app._current_page, "words")
        self.assertEqual(self.app.words_tab.winfo_manager(), "pack")
        self.assertEqual(self.app.logs_tab.winfo_manager(), "")
        for widget in (
            self.app.mic_status, self.app.status, self.app.input_toggle_button, self.app._restart_button,
            self.app.quick_word_entry, self.app.quick_add_feedback, self.app.undo_word_button,
        ):
            self.assertTrue(widget.winfo_ismapped(), widget)
        self.assertEqual(self.app.input_toggle_button.cget("style"), "InputEnabled.TButton")
        self.assertEqual(self.app._restart_button.cget("text"), "重启输入引擎")
        self.assertEqual(self.app.quick_word_placeholder.winfo_manager(), "place")

    def test_missing_microphone_uses_offline_style_without_breaking_status(self):
        self.mic_device = None
        # preferred_input_device 返回 None 时界面应显示未连接，而不是继续显示在线
        with patch.object(sm, "preferred_input_device", return_value=None):
            self.app.refresh_microphone_status()
        self.assertIn("未连接", self.app.mic_status.cget("text"))
        self.assertEqual(self.app.mic_status.cget("style"), "MicOffline.TLabel")

    def test_enter_quick_add_saves_correct_word_immediately_and_undo_reverts(self):
        entry = self.app.quick_word_entry
        self.assertTrue(entry.bind("<Return>"), "回车必须绑定快加保存")
        self._map_app()
        entry.insert(0, "  新词  ")
        entry.focus_force()
        self.app.update()
        entry.event_generate("<Return>")
        self.app.update()
        self.assertEqual(self.client_words, ["已有词 | 别名", "新词"])
        self.assertEqual(len(self.writes), 1)
        path, saved, header = self.writes[0]
        self.assertEqual(path, sm.HOT_FILE)
        self.assertEqual(saved, ["已有词 | 别名", "新词"])
        self.assertEqual(header, HOTWORD_FILE_HEADER)
        self.assertEqual(entry.get(), "")
        self.assertIn("已保存“新词”", self.app.quick_add_feedback.cget("text"))
        self.assertIn("新词", self.app.status.cget("text"))
        self.assertEqual(str(self.app.undo_word_button.cget("state")), "normal")
        rows = [self.app._word_tables["client"].item(item, "values") for item in self.app._word_tables["client"].get_children()]
        self.assertIn(("2", "新词"), [tuple(row[:2]) for row in rows])
        self.assertEqual(self.app.page_heading.cget("text"), "常用词  ·  2 条")
        selected = self.app._word_tables["client"].selection()
        self.assertTrue(selected)
        self.assertEqual(self.app._word_tables["client"].item(selected[-1], "values")[1], "新词")

        self.app._undo_quick_word()
        self.assertEqual(self.client_words, ["已有词 | 别名"])
        self.assertEqual(len(self.writes), 2)
        self.assertEqual(self.writes[-1][1], ["已有词 | 别名"])
        self.assertIn("已撤销添加“新词”", self.app.quick_add_feedback.cget("text"))
        self.assertEqual(self.app.page_heading.cget("text"), "常用词  ·  1 条")
        self.assertEqual(str(self.app.undo_word_button.cget("state")), "disabled")

    def test_duplicate_or_empty_quick_add_is_not_saved_and_gives_clear_feedback(self):
        self.app.quick_word_entry.insert(0, "已有词")
        self.app._quick_add_common_word()
        self.assertEqual(self.writes, [])
        self.assertEqual(self.client_words, ["已有词 | 别名"])
        self.assertIn("已在常用词中", self.app.quick_add_feedback.cget("text"))
        self.assertEqual(str(self.app.undo_word_button.cget("state")), "disabled")

        self.app.quick_word_entry.delete(0, "end")
        self.app.quick_word_entry.insert(0, "   ")
        self.app._quick_add_common_word()
        self.assertIn("请输入正确词", self.app.quick_add_feedback.cget("text"))
        self.assertEqual(self.writes, [])

    def test_failed_quick_add_write_rolls_back_state_and_reports_error(self):
        self.write_failure = OSError("denied")
        self.app.quick_word_entry.insert(0, "新词")
        self.app._quick_add_common_word()
        self.assertEqual(self.client_words, ["已有词 | 别名"])
        self.assertEqual(self.app._word_values["client"], ["已有词 | 别名"])
        self.assertEqual(self.writes, [])
        self.assertIn("保存失败", self.app.quick_add_feedback.cget("text"))
        self.assertIn("保存失败", self.app.status.cget("text"))
        self.assertEqual(str(self.app.undo_word_button.cget("state")), "disabled")

    def test_quick_add_undo_preserves_disk_comments_other_words_and_later_edits(self):
        self.hot_doc = "# 置顶注释\n已有词 | 别名一 | 别名二\n\n# 尾部注释\n"
        self.app._word_values["client"] = parse_hotword_entries(self.hot_doc)
        self.app._refresh_word_table("client")
        self.app.quick_word_entry.insert(0, "新词")
        self.app._quick_add_common_word()
        self.assertIn("# 置顶注释", self.hot_doc)
        self.assertIn("# 尾部注释", self.hot_doc)
        self.assertIn("已有词 | 别名一 | 别名二", self.hot_doc)
        self.assertIn("\n新词\n", self.hot_doc)

        # 快加后磁盘又被编辑：其它词的别名变化并新增后续词，撤销不能覆盖这些编辑。
        self.hot_doc = self.hot_doc.replace("别名一 | 别名二", "别名一 | 新别名") + "后续编辑词\n"
        self.app._undo_quick_word()
        self.assertNotIn("\n新词\n", self.hot_doc)
        self.assertIn("已有词 | 别名一 | 新别名", self.hot_doc)
        self.assertIn("后续编辑词", self.hot_doc)
        self.assertIn("# 置顶注释", self.hot_doc)
        self.assertIn("# 尾部注释", self.hot_doc)
        self.assertIn("已撤销添加“新词”", self.app.quick_add_feedback.cget("text"))
        self.assertEqual(self.app._word_values["client"], ["已有词 | 别名一 | 新别名", "后续编辑词"])

    def test_undo_does_not_remove_added_row_after_it_was_modified(self):
        self.app.quick_word_entry.insert(0, "新词")
        self.app._quick_add_common_word()
        updated_doc = self.hot_doc.replace("\n新词\n", "\n新词 | 误识别\n")
        self.hot_doc = updated_doc
        before_writes = len(self.writes)
        self.app._undo_quick_word()
        self.assertEqual(self.hot_doc, updated_doc)
        self.assertEqual(len(self.writes), before_writes)
        self.assertIn("已被修改，未撤销", self.app.quick_add_feedback.cget("text"))
        self.assertEqual(str(self.app.undo_word_button.cget("state")), "disabled")

    def test_multiline_paste_dedupes_and_batch_undo_preserves_other_edits(self):
        self.hot_doc = "# 置顶\n已有词 | 别名\n# 尾部\n"
        self.client_words[:] = parse_hotword_entries(self.hot_doc)
        self.app._word_values["client"] = list(self.client_words)
        self.app._refresh_word_table("client")
        self._map_app()
        entry = self.app.quick_word_entry
        self.app.clipboard_clear()
        self.app.clipboard_append("新词一\n新词二\n已有词\n新词一\n\n")
        entry.focus_force()
        self.app.update()
        entry.event_generate("<<Paste>>")
        self.app.update()
        self.assertIn("\n", entry.get())
        self.app._quick_add_common_word()
        self.assertEqual(self.client_words, ["已有词 | 别名", "新词一", "新词二"])
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.app.page_heading.cget("text"), "常用词  ·  3 条")
        self.assertIn("已保存 2 条新词", self.app.quick_add_feedback.cget("text"))
        self.assertIn("跳过 2 条重复", self.app.quick_add_feedback.cget("text"))
        selected = self.app._word_tables["client"].selection()
        self.assertEqual(len(selected), 2)
        self.assertEqual(
            {self.app._word_tables["client"].item(item, "values")[1] for item in selected},
            {"新词一", "新词二"},
        )

        # 快加后又改了别处：撤销整批新增不能覆盖这些编辑。
        self.hot_doc = self.hot_doc.replace("已有词 | 别名", "已有词 | 改过的别名")
        self.hot_doc = self.hot_doc.replace("# 尾部\n", "# 尾部\n后来新增\n")
        self.app._undo_quick_word()
        self.assertEqual(self.client_words, ["已有词 | 改过的别名", "后来新增"])
        self.assertIn("# 置顶", self.hot_doc)
        self.assertIn("# 尾部", self.hot_doc)
        self.assertIn("已撤销添加 2 条", self.app.quick_add_feedback.cget("text"))
        self.assertEqual(self.app.page_heading.cget("text"), "常用词  ·  2 条")

    def test_delete_key_removes_selected_auto_saves_and_undo_restores_with_edits(self):
        self.hot_doc = "# 注释\n已有词 | 别名一 | 别名二\n保留词\n# 尾部\n"
        self.client_words[:] = parse_hotword_entries(self.hot_doc)
        self.app._word_values["client"] = list(self.client_words)
        self.app._refresh_word_table("client")
        self._map_app()
        table = self.app._word_tables["client"]
        target_item = next(
            item for item in table.get_children()
            if table.item(item, "values")[1] == "已有词"
        )
        table.selection_set(target_item)
        table.focus(target_item)
        table.focus_set()
        self.app.update()
        self.assertTrue(table.bind("<Delete>"))
        self.app._delete_words("client")
        self.app.update()
        self.assertEqual(self.client_words, ["保留词"])
        self.assertEqual(len(self.writes), 1)
        self.assertNotIn("已有词", self.hot_doc)
        self.assertIn("保留词\n", self.hot_doc)
        self.assertIn("# 注释", self.hot_doc)
        self.assertIn("# 尾部", self.hot_doc)
        self.assertIn("已删除 1 条并自动保存", self.app.quick_add_feedback.cget("text"))
        self.assertEqual(self.app.page_heading.cget("text"), "常用词  ·  1 条")
        self.assertEqual(str(self.app.undo_word_button.cget("state")), "normal")

        # 删除后磁盘又有其他编辑，撤销只恢复被删行。
        self.hot_doc = self.hot_doc.replace("保留词", "保留词 | 新别名")
        self.hot_doc = self.hot_doc.replace("# 尾部\n", "# 尾部\n后来词\n")
        self.app._undo_quick_word()
        self.assertIn("已有词 | 别名一 | 别名二", self.client_words)
        self.assertIn("保留词 | 新别名", self.client_words)
        self.assertIn("后来词", self.client_words)
        self.assertIn("# 注释", self.hot_doc)
        self.assertIn("# 尾部", self.hot_doc)
        self.assertIn("已撤销删除 1 条", self.app.quick_add_feedback.cget("text"))

    def test_double_click_edit_target_auto_saves_and_keeps_hidden_aliases(self):
        self.hot_doc = "# 注释\n目标 | 黑名单一 | 黑名单二\n其它 | 别名\n# 尾部\n"
        self.client_words[:] = parse_hotword_entries(self.hot_doc)
        self.app._word_values["client"] = list(self.client_words)
        self.app._refresh_word_table("client")
        self._map_app()
        table = self.app._word_tables["client"]
        self.assertEqual(tuple(table["columns"]), ("number", "part0"))
        target_item = next(
            item for item in table.get_children()
            if table.item(item, "values")[1] == "目标"
        )
        with patch.object(sm.simpledialog, "askstring", return_value="新目标"):
            self.app._edit_client_word_cell(target_item, "#2")
        self.assertEqual(self.client_words, ["新目标 | 黑名单一 | 黑名单二", "其它 | 别名"])
        self.assertEqual(len(self.writes), 1)
        self.assertIn("# 注释", self.hot_doc)
        self.assertIn("# 尾部", self.hot_doc)
        self.assertIn("其它 | 别名", self.hot_doc)
        self.assertIn("已自动保存“新目标”", self.app.quick_add_feedback.cget("text"))
        self.assertEqual(tuple(table["columns"]), ("number", "part0"))
        selected = table.selection()
        self.assertTrue(selected)
        self.assertEqual(table.item(selected[-1], "values")[1], "新目标")

        self.app._undo_quick_word()
        self.assertEqual(self.client_words, ["目标 | 黑名单一 | 黑名单二", "其它 | 别名"])
        self.assertIn("目标 | 黑名单一 | 黑名单二", self.hot_doc)
        self.assertIn("其它 | 别名", self.hot_doc)

    def test_alias_columns_are_hidden_by_default_and_shown_with_advanced_panel(self):
        table = self.app._word_tables["client"]
        self.assertEqual(tuple(table["columns"]), ("number", "part0"))
        self.app._toggle_alias_advanced()
        self.assertIn("part1", tuple(table["columns"]))
        self.app._toggle_alias_advanced()
        self.assertEqual(tuple(table["columns"]), ("number", "part0"))

    def test_sidebar_brand_and_compact_header_avoid_english_and_redundant_text(self):
        self._map_app("860x560+10+10")
        self.assertEqual(self.app._layout_mode, "compact")
        self.assertEqual(self.app.brand_label.cget("text"), "本地语音")
        brand_icon = self.app._brand_icon
        if isinstance(brand_icon, tk.Canvas):
            self.assertGreaterEqual(len(brand_icon.find_all()), 5)
        else:
            # 统一应用紫色麦克风图标改为图像标签，加载失败时保留符号回退。
            self.assertTrue(str(brand_icon.cget("image") or "") or brand_icon.cget("text"))
        self.assertEqual(self.app.page_subtitle.winfo_manager(), "")
        self.assertEqual(self.app._restart_button.cget("style"), "Card.TButton")
        self.assertEqual(self.app.input_toggle_button.cget("style"), "InputEnabled.TButton")
        self.assertEqual(int(self.app._word_tables["client"].cget("height")), 4)
        self.assertFalse(hasattr(self.app, "_sidebar_footer_detail"))
        self.app._set_engine_status("本地输入引擎已就绪（麦克风每 5 秒自动重连检查）")
        self.assertEqual(self.app.status.cget("text"), "引擎已就绪")

    def test_alias_rules_are_collapsed_by_default_and_toggle_open(self):
        self.assertFalse(self.app._alias_advanced_open)
        self.assertEqual(self.app._alias_advanced_frame.winfo_manager(), "")
        self.assertIn("▸", self.app._alias_toggle_button.cget("text"))
        self._map_app()
        self.assertEqual(self.app._alias_advanced_frame.winfo_manager(), "")
        self.app._toggle_alias_advanced()
        self.app.update_idletasks()
        self.assertTrue(self.app._alias_advanced_open)
        self.assertEqual(self.app._alias_advanced_frame.winfo_manager(), "pack")
        self.assertIn("▾", self.app._alias_toggle_button.cget("text"))
        self.app._toggle_alias_advanced()
        self.assertEqual(self.app._alias_advanced_frame.winfo_manager(), "")
        self.assertIn("▸", self.app._alias_toggle_button.cget("text"))

    def test_alias_add_autosaves_and_qwen_servers_page_stays_hidden(self):
        self.app._word_entries["client"].insert(0, "主词")
        self.app._word_alias_entries["client"].insert(0, "错词 | 错词二")
        self.app._add_word("client")
        self.assertEqual(self.client_words, ["已有词 | 别名", "主词 | 错词 | 错词二"])
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes[0][1][-1], "主词 | 错词 | 错词二")
        self.assertIn("已保存", self.app.quick_add_feedback.cget("text"))
        self.assertEqual(self.app._word_entries["client"].get(), "")
        self.assertEqual(self.app._word_alias_entries["client"].get(), "")

        self.app._show_word_page("server")
        self.assertEqual(self.app._current_word_page, "client")
        self.assertEqual(self.app._word_pages["client"].winfo_manager(), "pack")
        self.assertEqual(self.app._word_pages["server"].winfo_manager(), "")
        self.app._show_page("logs")
        self.assertEqual(self.app._current_page, "logs")
        self.assertEqual(self.app.page_heading.cget("text"), "运行日志")
        self.assertEqual(self.app.logs_tab.winfo_manager(), "pack")
        self.assertEqual(self.app.words_tab.winfo_manager(), "")

    def test_non_qwen_engine_keeps_server_hotword_entry_available(self):
        try:
            self.app.update_idletasks()
            self.app.destroy()
        except tk.TclError:
            pass
        with patch.object(sm.ServerConfig, "model_type", "sensevoice"):
            self.app = sm.CapsWriterManager()
            self.app.withdraw()
            self.assertTrue(self.app._server_word_page_visible)
            self.assertEqual(self.app._word_nav_buttons["server"].winfo_manager(), "pack")
            self.app._show_word_page("server")
            self.assertEqual(self.app._current_word_page, "server")
            self.assertEqual(self.app._word_pages["server"].winfo_manager(), "pack")
            self.assertEqual(self.app._word_pages["client"].winfo_manager(), "")
            self.app._show_word_page("client")
            self.assertEqual(self.app._current_word_page, "client")

    def test_wide_and_narrow_layouts_stay_usable_and_candidate_tool_is_optional(self):
        self._map_app("1060x700+10+10")
        self.assertEqual(self.app._layout_mode, "wide")
        self.assertEqual(self.app._sidebar.winfo_width(), sidebar_width("wide"))
        self.assertEqual(self.app._client_words_main.winfo_manager(), "grid")
        # 默认只见常用词，候选词工具按需展开。
        self.assertEqual(self.app._article_panel.winfo_manager(), "")
        self.assertEqual(self.app._quick_add_card.winfo_manager(), "pack")
        self.assertGreater(self.app._client_words_main.winfo_width(), 300)
        self.app._toggle_candidate_panel()
        self.app.update()
        self.assertEqual(self.app._article_panel.winfo_manager(), "grid")
        self.app._toggle_candidate_panel()
        self.app.update()
        self.assertEqual(self.app._article_panel.winfo_manager(), "")

        self._map_app("720x560+10+10")
        self.assertEqual(self.app._layout_mode, "narrow")
        self.assertEqual(self.app._sidebar.winfo_width(), sidebar_width("narrow"))
        self.assertEqual(self.app.minsize(), (720, 560))
        self.assertEqual(self.app._client_words_main.winfo_manager(), "grid")
        self.assertEqual(self.app._article_panel.winfo_manager(), "")
        self.assertEqual(self.app._quick_add_card.winfo_manager(), "pack")
        self.assertTrue(self.app.quick_word_entry.winfo_ismapped())

        self.app._toggle_candidate_panel()
        self.app.update()
        self.assertTrue(self.app._candidate_panel_visible)
        self.assertEqual(self.app._article_panel.winfo_manager(), "grid")
        self.assertEqual(self.app._client_words_main.winfo_manager(), "")
        self.assertEqual(self.app._quick_add_card.winfo_manager(), "")
        self.assertIn("返回常用词", self.app._candidate_toggle_button.cget("text"))
        self.app._toggle_candidate_panel()
        self.app.update()
        self.assertFalse(self.app._candidate_panel_visible)
        self.assertEqual(self.app._client_words_main.winfo_manager(), "grid")
        self.assertEqual(self.app._article_panel.winfo_manager(), "")
        self.assertEqual(self.app._quick_add_card.winfo_manager(), "pack")

    def test_search_is_fast_with_500_words_and_860x560_shows_at_least_four_rows(self):
        entries = [f"词条{index:03d} | 别名{index:03d}" for index in range(1, 501)]
        self.client_words[:] = entries
        self.hot_doc = HOTWORD_FILE_HEADER + "\n" + "\n".join(entries) + "\n"
        self.app.reload_hotwords()
        self._map_app("860x560+10+10")
        self.assertEqual(self.app.page_heading.cget("text"), "常用词  ·  500 条")
        self.assertEqual(self.app._layout_mode, "compact")
        table = self.app._word_tables["client"]
        start = time.perf_counter()
        self.app._word_search["client"].set("词条500")
        elapsed = time.perf_counter() - start
        rows = table.get_children()
        self.assertLess(elapsed, 1.0)
        self.assertEqual(len(rows), 1)
        self.assertEqual(table.item(rows[0], "values")[1], "词条500")
        self.assertGreaterEqual(int(table.cget("height")), 4)

        self.app._word_search["client"].set("")
        self.app.update()
        self.assertGreaterEqual(int(table.cget("height")), 4)
        first_rows = table.get_children()[:4]
        self.assertEqual(len(first_rows), 4)
        for item in first_rows:
            bbox = table.bbox(item)
            self.assertTrue(bbox, f"860x560 下第 4 行应可见：{item}")

    def test_nav_buttons_have_explicit_hover_and_theme_styles_have_active_feedback(self):
        self.app._show_page("words")
        self.assertEqual(self.app._nav_buttons["words"].cget("background"), PALETTE["mint_bg"])
        self.app._set_nav_hover("logs")
        self.assertEqual(self.app._nav_buttons["logs"].cget("background"), PALETTE["hover"])
        self.assertEqual(self.app._nav_buttons["logs"].cget("foreground"), PALETTE["text"])
        self.assertEqual(self.app._nav_indicators["words"].cget("background"), PALETTE["mint"])
        self.app._set_nav_hover(None)
        self.assertEqual(self.app._nav_buttons["logs"].cget("background"), PALETTE["sidebar"])
        for key in ("words", "shortcuts", "mappings", "logs", "system"):
            self.assertTrue(self.app._nav_buttons[key].bind("<Enter>"))
            self.assertTrue(self.app._nav_buttons[key].bind("<Leave>"))
        style = ttk.Style(self.app)
        self.assertEqual(style.lookup("InputEnabled.TButton", "background", ("active",)), PALETTE["mint_hover"])
        self.assertEqual(style.lookup("InputPaused.TButton", "background", ("active",)), PALETTE["danger"])
        self.assertEqual(style.lookup("Accent.TButton", "background", ("active",)), PALETTE["mint_hover"])
        self.assertEqual(str(self.app._word_tables["client"].tag_configure("cw_hover", "background")), PALETTE["hover"])
        self.assertTrue(self.app._word_tables["client"].bind("<Motion>"))

    def test_nav_buttons_keep_six_texts_with_icons_and_borderless_soft_purple_selection(self):
        self._map_app()
        labels = {
            "recent": "最近输出",
            "words": "常用词",
            "shortcuts": "快捷键",
            "mappings": "转换词",
            "logs": "运行日志",
            "system": "系统设置",
        }
        for key, label in labels.items():
            button = self.app._nav_buttons[key]
            self.assertEqual(button.cget("text"), label)
            self.assertEqual(button._icon_name, key)
            self.assertTrue(button.find_withtag("cw_nav_icon"), key)
        self.app._show_page("words")
        selected = self.app._nav_buttons["words"]
        self.assertEqual(selected.cget("background"), PALETTE["mint_bg"])
        self.assertEqual(selected.cget("foreground"), PALETTE["mint_text"])
        self.assertEqual(selected._outline, "")
        self.assertEqual(selected._border_width, 0)
        self.assertIn("麦克风", self.app.mic_status.cget("text"))
        self.assertEqual(self.app.mic_status.cget("background"), PALETTE["success_bg"])
        self.assertTrue(self.app.mic_status.find_withtag("cw_status_bg"))


if __name__ == "__main__":
    import unittest

    unittest.main()
