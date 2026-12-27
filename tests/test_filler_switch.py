# coding: utf-8
"""去语气词开关回归测试；所有配置读写都重定向到临时目录。"""

from __future__ import annotations

import json
import tempfile
import tkinter as tk
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cw_history_ui as history_ui
from core import runtime_settings
from core.runtime_settings import load_settings, save_settings
from cw_ui import PALETTE
from cw_history_ui import RecentOutputsPage


class SettingsPersistenceTests(unittest.TestCase):
    """remove_fillers 与旧配置合并、未知字段保留及原子写入。"""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.settings_path = Path(self._temp.name) / "capswriter-settings.json"
        self.assertNotEqual(
            self.settings_path,
            runtime_settings.ROOT_DIR / "capswriter-settings.json",
        )
        self._path_patch = patch.object(
            runtime_settings, "SETTINGS_PATH", self.settings_path,
        )
        self._path_patch.start()
        self.addCleanup(self._path_patch.stop)

    def _write_raw(self, payload) -> None:
        text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        self.settings_path.write_text(text, encoding="utf-8")

    def test_missing_or_invalid_config_always_includes_remove_fillers_true(self):
        self.assertTrue(type(load_settings()["remove_fillers"]) is bool)
        self.assertTrue(load_settings()["remove_fillers"])
        self.assertEqual(load_settings()["shortcuts"][0]["key"], "caps_lock")

        for raw in ("not json", "[]", "null", '{"remove_fillers": "false"}'):
            self._write_raw(raw)
            loaded = load_settings()
            self.assertTrue(type(loaded["remove_fillers"]) is bool)
            self.assertTrue(loaded["remove_fillers"])

    def test_old_config_without_toggle_loads_true_and_preserves_existing_values(self):
        shortcuts = [{"key": "f8", "type": "keyboard", "enabled": True}]
        self._write_raw({
            "shortcuts": shortcuts,
            "legacy_note": {"keep": True},
            "custom_number": 7,
        })
        loaded = load_settings()
        self.assertTrue(loaded["remove_fillers"])
        self.assertEqual(loaded["shortcuts"], shortcuts)
        self.assertEqual(loaded["legacy_note"], {"keep": True})
        self.assertEqual(loaded["custom_number"], 7)

        self._write_raw({"shortcuts": shortcuts, "remove_fillers": False})
        self.assertFalse(load_settings()["remove_fillers"])

    def test_saving_toggle_keeps_shortcuts_unknown_fields_and_removes_temp_file(self):
        shortcuts = [{"key": "x2", "type": "mouse", "enabled": True}]
        self._write_raw({
            "shortcuts": shortcuts,
            "remove_fillers": True,
            "unknown_list": ["alpha", "beta"],
            "unknown_flag": {"nested": 1},
        })

        save_settings({"remove_fillers": False})

        payload = json.loads(self.settings_path.read_text(encoding="utf-8"))
        self.assertIs(payload["remove_fillers"], False)
        self.assertEqual(payload["shortcuts"], shortcuts)
        self.assertEqual(payload["unknown_list"], ["alpha", "beta"])
        self.assertEqual(payload["unknown_flag"], {"nested": 1})
        self.assertFalse(self.settings_path.with_suffix(".json.tmp").exists())
        self.assertEqual(list(self.settings_path.parent.iterdir()), [self.settings_path])

    def test_old_shortcut_save_keeps_toggle_and_unknown_fields(self):
        self._write_raw({
            "shortcuts": [{"key": "f7", "type": "keyboard", "enabled": True}],
            "remove_fillers": False,
            "future_field": "保留",
        })
        new_shortcuts = [{"key": "f8", "type": "keyboard", "enabled": True}]

        save_settings({"shortcuts": new_shortcuts})

        loaded = load_settings()
        self.assertEqual(loaded["shortcuts"], new_shortcuts)
        self.assertIs(loaded["remove_fillers"], False)
        self.assertEqual(loaded["future_field"], "保留")

    def test_old_shortcut_save_on_config_without_toggle_adds_default_true(self):
        self._write_raw({
            "shortcuts": [{"key": "f7", "type": "keyboard", "enabled": True}],
            "future_field": "保留",
        })
        save_settings({"shortcuts": []})
        loaded = load_settings()
        self.assertEqual(loaded["shortcuts"], [])
        self.assertIs(loaded["remove_fillers"], True)
        self.assertEqual(loaded["future_field"], "保留")

    def test_atomic_replace_failure_keeps_original_and_cleans_temp(self):
        original = {
            "shortcuts": [],
            "remove_fillers": True,
            "future_field": "原值",
        }
        self._write_raw(original)
        before = self.settings_path.read_text(encoding="utf-8")

        with patch.object(Path, "replace", side_effect=OSError("磁盘只读")):
            with self.assertRaises(OSError):
                save_settings({"remove_fillers": False})

        self.assertEqual(self.settings_path.read_text(encoding="utf-8"), before)
        self.assertFalse(self.settings_path.with_suffix(".json.tmp").exists())
        self.assertEqual(load_settings()["remove_fillers"], True)


class FakeManager:
    """页面所需的最小管理器替身。"""

    def __init__(self, root: tk.Tk, status: tk.Label) -> None:
        self.root = root
        self.status = status
        self._current_page = "recent"

    def _font(self, size: int = 10, weight: str = "normal") -> tuple:
        return ("Microsoft YaHei UI", size, weight)

    def after(self, _ms: int, _callback=None, *_args):
        return "after-id"

    def after_cancel(self, _ident: str) -> None:
        pass

    def winfo_exists(self) -> int:
        return 1


class FillerSwitchUiTests(unittest.TestCase):
    """最近输出页去语气词勾选框的初始态、交互、失败回滚与窄窗口布局。"""

    def setUp(self) -> None:
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.settings_path = Path(self._temp.name) / "capswriter-settings.json"
        self._path_patch = patch.object(
            runtime_settings, "SETTINGS_PATH", self.settings_path,
        )
        self._path_patch.start()
        self.addCleanup(self._path_patch.stop)

        self.root = tk.Tk()
        self.root.geometry("700x460+30+30")
        self.addCleanup(self._destroy_root)
        self.status = tk.Label(self.root, text="就绪")
        self.status.pack(fill="x")
        self.manager = FakeManager(self.root, self.status)

        self.records: list[dict] = [
            {"id": "a", "text": "呃这个已存记录不改", "created_at": 100.0},
        ]
        self.load_calls = 0
        self.clear_calls = 0
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)
        self._stack.enter_context(
            patch.object(history_ui, "load_outputs", side_effect=self._fake_load),
        )
        self._stack.enter_context(
            patch.object(history_ui, "clear_outputs", side_effect=self._fake_clear),
        )
        self.page: RecentOutputsPage | None = None

    def _destroy_root(self) -> None:
        try:
            self.root.update_idletasks()
            self.root.destroy()
        except tk.TclError:
            pass

    def _fake_load(self, limit: int = 500):
        self.load_calls += 1
        return [dict(item) for item in self.records]

    def _fake_clear(self) -> None:
        self.clear_calls += 1
        self.records.clear()

    def _write_settings(self, payload: dict) -> None:
        self.settings_path.write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8",
        )

    def _read_settings(self) -> dict:
        return json.loads(self.settings_path.read_text(encoding="utf-8"))

    def _make_page(self) -> RecentOutputsPage:
        self.page = RecentOutputsPage(self.root, self.manager, colors=PALETTE)
        self.page.pack(fill="both", expand=True)
        self.root.update()
        return self.page

    def _click_toggle_at(self, x: int, y: int) -> None:
        toggle = self.page.remove_fillers_toggle
        toggle.event_generate("<ButtonPress-1>", x=x, y=y)
        toggle.event_generate("<ButtonRelease-1>", x=x, y=y)
        self.root.update_idletasks()

    def _click_toggle_whole_segment(self) -> None:
        toggle = self.page.remove_fillers_toggle
        self._click_toggle_at(
            max(1, toggle.winfo_width() - 2), max(1, toggle.winfo_height() // 2),
        )

    def test_default_checked_style_and_label(self):
        self.page = self._make_page()
        toggle = self.page.remove_fillers_toggle
        self.assertTrue(toggle.checked)
        self.assertTrue(self.page.remove_fillers)
        self.assertTrue(self.page.remove_fillers_var.get())

        self.assertEqual(
            toggle.itemcget(toggle.find_withtag("cw_filler_toggle_text")[0], "text"),
            "去语气词",
        )
        self.assertEqual(
            toggle.itemcget(toggle.find_withtag("cw_filler_toggle_bg")[0], "fill"),
            PALETTE["mint_bg"],
        )
        self.assertEqual(
            toggle.itemcget(toggle.find_withtag("cw_filler_toggle_text")[0], "fill"),
            PALETTE["mint_text"],
        )
        self.assertEqual(
            toggle.itemcget(toggle.find_withtag("cw_filler_toggle_box")[0], "fill"),
            PALETTE["mint"],
        )
        self.assertTrue(toggle.find_withtag("cw_filler_toggle_check"))

    def test_saved_false_config_starts_unchecked_and_palette_is_dark(self):
        self._write_settings({
            "shortcuts": [{"key": "f8", "type": "keyboard", "enabled": True}],
            "remove_fillers": False,
            "future_field": 42,
        })
        self.page = self._make_page()
        toggle = self.page.remove_fillers_toggle
        self.assertFalse(toggle.checked)
        self.assertFalse(self.page.remove_fillers)
        self.assertFalse(self.page.remove_fillers_var.get())
        self.assertFalse(toggle.find_withtag("cw_filler_toggle_check"))
        self.assertEqual(
            toggle.itemcget(toggle.find_withtag("cw_filler_toggle_bg")[0], "fill"),
            PALETTE["surface"],
        )
        self.assertEqual(
            toggle.itemcget(toggle.find_withtag("cw_filler_toggle_text")[0], "fill"),
            PALETTE["muted"],
        )

    def test_click_whole_segment_persists_keeps_shortcuts_and_reports_next_input(self):
        shortcuts = [{"key": "caps_lock", "type": "keyboard", "enabled": True}]
        self._write_settings({
            "shortcuts": shortcuts,
            "remove_fillers": True,
            "future_field": {"keep": True},
        })
        self.page = self._make_page()
        self.page.refresh(force=True)
        before_records = [dict(item) for item in self.records]
        before_displayed = list(self.page.displayed_ids)
        load_calls = self.load_calls

        self._click_toggle_whole_segment()

        toggle = self.page.remove_fillers_toggle
        self.assertFalse(toggle.checked)
        self.assertFalse(self.page.remove_fillers)
        self.assertFalse(self.page.remove_fillers_var.get())
        settings = self._read_settings()
        self.assertIs(settings["remove_fillers"], False)
        self.assertEqual(settings["shortcuts"], shortcuts)
        self.assertEqual(settings["future_field"], {"keep": True})
        self.assertIn("下一次输入生效", self.status.cget("text"))
        self.assertIn("不改已存记录", self.status.cget("text"))
        self.assertEqual(self.records, before_records)
        self.assertEqual(self.page.displayed_ids, before_displayed)
        self.assertEqual(self.load_calls, load_calls)
        self.assertEqual(self.clear_calls, 0)

        # 点击最左侧角落也应属于整段热区，再次切换回开启。
        self._click_toggle_at(2, max(1, toggle.winfo_height() - 2))
        self.assertTrue(self.page.remove_fillers_toggle.checked)
        self.assertTrue(self.page.remove_fillers)
        self.assertIs(self._read_settings()["remove_fillers"], True)
        self.assertIn("已开启去语气词", self.status.cget("text"))
        self.assertEqual(self.clear_calls, 0)
        self.assertEqual(self.records, before_records)

    def test_save_failure_restores_ui_and_reports_error(self):
        self._write_settings({
            "shortcuts": [{"key": "f8", "type": "keyboard", "enabled": True}],
            "remove_fillers": False,
        })
        self.page = self._make_page()
        self.page.refresh(force=True)
        before_records = [dict(item) for item in self.records]
        before_displayed = list(self.page.displayed_ids)
        with patch.object(history_ui, "save_settings", side_effect=OSError("磁盘只读")):
            self._click_toggle_whole_segment()

        toggle = self.page.remove_fillers_toggle
        self.assertFalse(toggle.checked)
        self.assertFalse(self.page.remove_fillers)
        self.assertFalse(self.page.remove_fillers_var.get())
        self.assertIn("保存失败", self.status.cget("text"))
        self.assertIn("恢复", self.status.cget("text"))
        self.assertIs(self._read_settings()["remove_fillers"], False)
        self.assertEqual(self.records, before_records)
        self.assertEqual(self.page.displayed_ids, before_displayed)
        self.assertEqual(self.clear_calls, 0)

    def test_text_polish_toggle_persists_and_keeps_remove_fillers(self):
        self._write_settings({"remove_fillers": False})
        self.page = self._make_page()
        self.root.update()
        self.assertFalse(self.page.text_polish_toggle.checked)
        self.assertGreater(self.page.text_polish_toggle.winfo_width(), 0)
        self.page.toggle_text_polish()
        settings = self._read_settings()
        self.assertTrue(settings.get("text_polish"))
        self.assertFalse(settings.get("remove_fillers"))
        self.page.toggle_text_polish()
        settings = self._read_settings()
        self.assertFalse(settings.get("text_polish"))
        self.assertFalse(settings.get("remove_fillers"))

    def test_narrow_860_content_width_keeps_toggle_and_search_unobscured(self):
        # 启动管理器 860px 紧凑布局：132px 侧栏 + 两侧 14px 留白后内容宽 700px。
        self.root.geometry("700x460+30+30")
        self.page = self._make_page()
        self.root.update()
        toolbar = self.page.toolbar
        search = self.page.search_entry
        toggle = self.page.remove_fillers_toggle
        clear_search = self.page.clear_search_button
        count = self.page.count_label
        clear = self.page.clear_button

        toolbar_width = toolbar.winfo_width()
        self.assertGreaterEqual(toolbar_width, 650)
        self.assertGreater(search.winfo_width(), 120)
        self.assertGreaterEqual(toggle.winfo_width(), toggle.winfo_reqwidth())
        self.assertGreater(toggle.winfo_height(), 0)
        self.assertEqual(toggle.winfo_height(), search.winfo_height())

        search_right = search.winfo_x() + search.winfo_width()
        toggle_left = toggle.winfo_x()
        toggle_right = toggle_left + toggle.winfo_width()
        clear_search_left = clear_search.winfo_x()
        clear_search_right = clear_search_left + clear_search.winfo_width()
        count_left = count.winfo_x()
        count_right = count_left + count.winfo_width()
        clear_left = clear.winfo_x()
        clear_right = clear_left + clear.winfo_width()

        self.assertGreaterEqual(toggle_left, search_right)
        self.assertGreaterEqual(clear_search_left, toggle_right)
        self.assertGreaterEqual(count_left, clear_search_right)
        self.assertGreaterEqual(clear_left, count_right)
        self.assertLessEqual(toggle_right, toolbar_width)
        self.assertLessEqual(clear_search_right, toolbar_width)
        self.assertLessEqual(count_right, toolbar_width)
        self.assertLessEqual(clear_right, toolbar_width)

        for widget in (search, toggle, clear_search, count, clear):
            self.assertLessEqual(widget.winfo_x() + widget.winfo_width(), toolbar_width)
            self.assertGreaterEqual(widget.winfo_y(), 0)
            self.assertLessEqual(widget.winfo_y() + widget.winfo_height(), toolbar.winfo_height())

    def test_toggle_keyboard_invokes_same_save_path(self):
        self.page = self._make_page()
        toggle = self.page.remove_fillers_toggle
        self.assertEqual(toggle._on_key_invoke(), "break")
        self.root.update_idletasks()
        self.assertFalse(toggle.checked)
        self.assertFalse(self.page.remove_fillers)
        self.assertIs(self._read_settings()["remove_fillers"], False)


if __name__ == "__main__":
    unittest.main()
