# coding: utf-8
"""最近输出页面回归测试；全部使用假数据，不读取真实记录、热词或日志。"""

from __future__ import annotations

import time
import tkinter as tk
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import cw_history_ui as history_ui
import start_manager as sm
from cw_ui import (
    HOTWORD_FILE_HEADER,
    PALETTE,
    RADIUS_CARD,
    RADIUS_CONTROL,
    RADIUS_FIELD,
    RADIUS_STATUS,
    RoundedEntry,
)
from cw_history_ui import (
    RecentOutputsPage,
    format_output_time,
    normalize_outputs,
)


class FakeManager:
    """最小管理器替身：只提供页面需要的字体、状态栏、after 与存在性检查。"""

    def __init__(self, root: tk.Tk, status: tk.Label) -> None:
        self.root = root
        self.status = status
        self._current_page = "recent"
        self.after_calls: list[tuple[int, object]] = []
        self.cancelled: list[str] = []

    def _font(self, size: int = 10, weight: str = "normal") -> tuple:
        return ("Microsoft YaHei UI", size, weight)

    def after(self, ms: int, callback=None, *args):
        self.after_calls.append((ms, callback))
        return f"after-{len(self.after_calls)}"

    def after_cancel(self, ident: str) -> None:
        self.cancelled.append(str(ident))

    def winfo_exists(self) -> int:
        return 1


class RecentUiTestBase(TestCase):
    def setUp(self) -> None:
        self.root = tk.Tk()
        self.root.geometry("680x460+30+30")
        self.addCleanup(self._destroy_root)
        self.status = tk.Label(self.root, text="就绪")
        self.status.pack(fill="x")
        self.manager = FakeManager(self.root, self.status)
        self.records: list[dict] = []
        self.load_error: Exception | None = None
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)

        def fake_load(limit: int = 500):
            if self.load_error is not None:
                raise self.load_error
            return [dict(item) for item in self.records]

        def fake_clear():
            self.records.clear()

        self._stack.enter_context(patch.object(history_ui, "load_outputs", side_effect=fake_load))
        self._stack.enter_context(patch.object(history_ui, "clear_outputs", side_effect=fake_clear))
        self.page = RecentOutputsPage(self.root, self.manager, colors=PALETTE)
        self.page.pack(fill="both", expand=True)
        self.root.update()

    def _destroy_root(self) -> None:
        try:
            self.root.update_idletasks()
            self.root.destroy()
        except tk.TclError:
            pass

    def _seed(self, *entries: tuple[str, str, float]) -> None:
        self.records = [
            {"id": item_id, "text": text, "created_at": created_at}
            for item_id, text, created_at in entries
        ]

    def _texts_in_order(self) -> list[str]:
        return [self.page.canvas.itemcget(item, "text") for item in self.page.canvas.find_withtag("cw_recent_text")]

    def _press_copy(self, item_id: str) -> None:
        data = self.page._button_items[item_id]
        event = SimpleNamespace(x=(data["x1"] + data["x2"]) / 2, y=(data["y1"] + data["y2"]) / 2)
        self.page._on_canvas_click(event)


class RecentOutputsPageTests(RecentUiTestBase):
    def test_newest_first_multiline_full_copy_and_button_feedback(self):
        newest_text = "第一行最新输出\n第二行包含换行\n第三行结尾"
        self._seed(
            ("old", "较旧输出", 100.0),
            ("new", newest_text, 300.0),
            ("mid", "中间输出", 200.0),
        )
        self.page.refresh(force=True)
        self.assertEqual(self.page.displayed_ids, ["new", "mid", "old"])
        self.assertEqual(self._texts_in_order(), [newest_text, "中间输出", "较旧输出"])
        self.assertEqual(self.page.count_label.cget("text"), "共 3 条")
        self.assertEqual(str(self.page.clear_button.cget("state")), "normal")

        self._press_copy("new")
        self.assertEqual(self.root.clipboard_get(), newest_text)
        self.assertIn("已复制", self.status.cget("text"))
        self.assertEqual(
            self.page.canvas.itemcget(self.page._button_items["new"]["text"], "text"), "已复制"
        )
        self.assertEqual(self.page.canvas.itemcget(self.page._button_items["new"]["bg"], "fill"), PALETTE["mint"])
        # 只反馈被点击的一条，其它卡片保持“复制”。
        self.assertEqual(
            self.page.canvas.itemcget(self.page._button_items["mid"]["text"], "text"), "复制"
        )

        token = self.page._copied_feedback["new"]
        self.page._expire_copy_feedback("new", token)
        self.assertEqual(
            self.page.canvas.itemcget(self.page._button_items["new"]["text"], "text"), "复制"
        )

    def test_search_filters_text_and_time_then_clear_restores_all(self):
        item_time = 1704164645.0
        time_text = format_output_time(item_time)
        self._seed(
            ("a", "完全不同的内容", item_time),
            ("b", "这里有关键词薄荷", 1704164700.0),
            ("c", "第三条输出", 1704164800.0),
        )
        self.page.refresh(force=True)

        self.page.search_var.set("关键词")
        self.root.update_idletasks()
        self.assertEqual(self.page.displayed_ids, ["b"])
        self.assertEqual(self.page.count_label.cget("text"), "匹配 1 / 3 条")
        self.assertEqual(str(self.page.clear_search_button.cget("state")), "normal")

        time_fragment = time_text.split()[1][:5]
        self.page.search_var.set(time_fragment)
        self.root.update_idletasks()
        self.assertIn("a", self.page.displayed_ids)
        self.assertEqual(self.page.filtered_items[0]["id"], "a")

        self.page.search_var.set("不存在的关键词")
        self.root.update_idletasks()
        self.assertEqual(self.page.displayed_ids, [])
        self.assertEqual(self.page.empty_state_kind, "search")
        self.assertIn("没有找到", self.page.empty_state_title)

        self.assertEqual(self.page.clear_search(), "break")
        self.root.update_idletasks()
        self.assertEqual(self.page.search_var.get(), "")
        self.assertEqual(self.page.displayed_ids, ["c", "b", "a"])
        self.assertEqual(str(self.page.clear_search_button.cget("state")), "disabled")

    def test_clear_requires_confirmation_and_then_shows_empty_state(self):
        self._seed(("a", "待清空输出", 100.0), ("b", "另一条", 200.0))
        self.page.refresh(force=True)
        with patch.object(history_ui.messagebox, "askyesno", return_value=False) as ask:
            self.assertFalse(self.page._confirm_clear())
        ask.assert_called_once()
        self.assertEqual(len(self.records), 2)
        self.assertEqual(self.page.displayed_ids, ["b", "a"])

        with patch.object(history_ui.messagebox, "askyesno", return_value=True) as ask:
            self.assertTrue(self.page._confirm_clear())
        ask.assert_called_once()
        self.assertEqual(self.records, [])
        self.assertEqual(self.page.displayed_ids, [])
        self.assertEqual(self.page.empty_state_kind, "empty")
        self.assertIn("还没有最近输出", self.page.empty_state_title)
        self.assertEqual(self.page.count_label.cget("text"), "共 0 条")
        self.assertEqual(str(self.page.clear_button.cget("state")), "disabled")
        self.assertEqual(str(self.page.clear_search_button.cget("state")), "disabled")

    def test_empty_and_error_states_are_explicit_and_recover(self):
        self.page.refresh(force=True)
        self.assertEqual(self.page.empty_state_kind, "empty")
        self.assertIn("最近 500 条", self.page.empty_state_detail)

        self.load_error = RuntimeError("数据库不可用")
        self.assertTrue(self.page.refresh(force=True))
        self.assertEqual(self.page.empty_state_kind, "error")
        self.assertEqual(self.page.empty_state_title, "读取失败")
        self.assertEqual(self.page.count_label.cget("text"), "读取失败")

        self.load_error = None
        self._seed(("a", "恢复后的输出", 123.0))
        self.assertTrue(self.page.refresh(force=True))
        self.assertEqual(self.page.empty_state_kind, "")
        self.assertEqual(self.page.displayed_ids, ["a"])

    def test_unchanged_refresh_does_not_redraw_but_new_data_updates(self):
        self._seed(("a", "稳定输出", 100.0))
        self.assertTrue(self.page.refresh(force=True))
        generation = self.page._draw_generation
        self.assertFalse(self.page.refresh())
        self.assertEqual(self.page._draw_generation, generation)

        self.records.insert(0, {"id": "b", "text": "新输出", "created_at": 200.0})
        self.assertTrue(self.page.refresh(force=True))
        self.assertEqual(self._texts_in_order(), ["新输出", "稳定输出"])

    def test_mousewheel_scrolls_and_refresh_preserves_reading_anchor(self):
        entries = [(f"id-{index:02d}", f"第 {index:02d} 条较长输出\n第二行内容", float(1000 + index)) for index in range(30)]
        self._seed(*entries)
        self.page.refresh(force=True)
        self.root.update()
        self.assertGreater(self.page._content_height, self.page.canvas.winfo_height())

        self.page.canvas.yview_moveto(0.0)
        self.root.update_idletasks()
        before_fraction = self.page.canvas.yview()[0]
        event = SimpleNamespace(delta=-120, num=None)
        self.assertEqual(self.page._on_mousewheel(event), "break")
        self.root.update()
        self.assertGreater(self.page.canvas.yview()[0], before_fraction)

        self.page.canvas.yview_moveto(0.45)
        self.root.update_idletasks()
        anchor = self.page._capture_scroll_anchor()
        self.assertIsNotNone(anchor)
        self.assertNotEqual(anchor[0], "__fraction__")

        # 自动刷新插入最新输出后，原本顶部那条仍需停在顶部附近，不打断阅读。
        self.records.insert(0, {"id": "brand-new", "text": "刚刚新增输出", "created_at": 9999.0})
        self.assertTrue(self.page.refresh(force=True))
        self.root.update_idletasks()
        after_anchor = self.page._capture_scroll_anchor()
        self.assertIsNotNone(after_anchor)
        self.assertEqual(after_anchor[0], anchor[0])
        self.assertAlmostEqual(float(after_anchor[1]), float(anchor[1]), delta=3.0)

    def test_normalize_and_time_format_handle_invalid_values(self):
        raw = [
            {"id": 7, "text": "整数 id", "created_at": "300.5"},
            {"id": "early", "text": "更早", "created_at": 100},
            "忽略",
            {"id": "bad-time", "text": "坏时间", "created_at": "oops"},
        ]
        items = normalize_outputs(raw)
        self.assertEqual([item["id"] for item in items], ["7", "early", "bad-time"])
        self.assertEqual(items[0]["created_at"], 300.5)
        self.assertEqual(items[2]["created_at"], 0.0)
        self.assertIsInstance(items[0]["id"], str)
        self.assertEqual(format_output_time("oops"), "时间未知")
        self.assertEqual(format_output_time(0), "时间未知")
        self.assertRegex(format_output_time(1704164645.0), r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")


class RoundedUiRegressionTests(TestCase):
    def test_radius_constants_stay_in_soft_range(self):
        for radius in (RADIUS_FIELD, RADIUS_CONTROL, RADIUS_STATUS, RADIUS_CARD):
            self.assertGreaterEqual(radius, 12)
            self.assertLessEqual(radius, 18)

    def test_rounded_entry_binds_configure_to_frame_not_inner_entry(self):
        # 回归：<Configure> 曾被转发到内部 Entry，导致不断自我缩小、主循环空转。
        root = tk.Tk()
        root.geometry("360x120+30+30")
        self.addCleanup(root.destroy)
        entry = RoundedEntry(root, colors=PALETTE, outer_bg=PALETTE["background"], width=240, height=36)
        entry.pack(padx=20, pady=20)
        root.update()
        self.assertEqual(entry._entry.bind("<Configure>"), "")
        self.assertTrue(tk.Frame.bind(entry, "<Configure>"))

        entry.insert(0, "搜索内容")
        entry.focus_set()
        first_size = (entry.winfo_width(), entry.winfo_height(), entry._entry.winfo_width(), entry._entry.winfo_height())
        for _ in range(5):
            root.update()
        second_size = (entry.winfo_width(), entry.winfo_height(), entry._entry.winfo_width(), entry._entry.winfo_height())
        self.assertEqual(first_size, second_size)
        self.assertGreater(first_size[2], 0)
        self.assertLess(first_size[2], first_size[0])
        self.assertEqual(entry.get(), "搜索内容")
        # 外部调用 bind() 仍可正常绑定到内部 Entry（回车、Escape 等）。
        entry.bind("<Return>", lambda _event: None)
        self.assertTrue(entry.bind("<Return>"))


class ManagerRecentDefaultTests(TestCase):
    def setUp(self) -> None:
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)
        info = SimpleNamespace(update_enabled=False, tag="test")
        hot_doc = HOTWORD_FILE_HEADER + "\n已有词 | 别名\n"
        patches = [
            patch.object(sm, "read_lines", side_effect=lambda _path: ["已有词 | 别名"]),
            patch.object(sm, "write_lines"),
            patch.object(sm.CapsWriterManager, "_read_hotword_document", lambda self, _path: hot_doc),
            patch.object(sm.CapsWriterManager, "_write_hotword_document"),
            patch.object(sm, "read_rule_rows", side_effect=lambda _path: ([], [])),
            patch.object(sm, "write_rule_rows"),
            patch.object(sm, "load_settings", side_effect=lambda: {"shortcuts": []}),
            patch.object(sm, "save_settings"),
            patch.object(sm, "is_startup_enabled", return_value=False),
            patch.object(sm, "load_release_info", return_value=info),
            patch.object(sm, "is_installed", return_value=False),
            patch.object(sm, "preferred_input_device", return_value=None),
            patch.object(sm.CapsWriterManager, "start_engine", lambda self: None),
            patch.object(sm.CapsWriterManager, "_start_tray", lambda self: None),
            patch.object(sm.CapsWriterManager, "_schedule_log_refresh", lambda self, delay_ms=1000: None),
            patch.object(sm.CapsWriterManager, "after", lambda self, ms, callback=None, *args: None),
            patch.object(history_ui, "load_outputs", lambda limit=500: []),
            patch.object(history_ui, "clear_outputs"),
        ]
        for patcher in patches:
            self._stack.enter_context(patcher)
        self.app = sm.CapsWriterManager()
        self.app.withdraw()
        self.addCleanup(self._destroy_app)

    def _destroy_app(self) -> None:
        try:
            self.app.update_idletasks()
            self.app.destroy()
        except tk.TclError:
            pass

    def test_default_page_is_recent_first_sidebar_item_and_words_is_second(self):
        self.assertEqual(self.app._current_page, "recent")
        self.assertEqual(self.app.page_heading.cget("text"), "最近输出")
        self.assertEqual(self.app.recent_tab.winfo_manager(), "pack")
        self.assertEqual(self.app.words_tab.winfo_manager(), "")
        self.assertEqual(list(self.app._nav_buttons.keys())[:2], ["recent", "words"])
        self.assertEqual(self.app._nav_buttons["recent"].cget("text"), "最近输出")
        self.assertEqual(self.app._nav_buttons["words"].cget("text"), "常用词")
        self.app.deiconify()
        self.app.update()
        self.assertEqual(self.app.geometry().split("+")[0], "860x560")
        self.assertEqual((self.app.winfo_width(), self.app.winfo_height()), (860, 560))
        self.assertEqual(self.app._nav_buttons["recent"].cget("background"), PALETTE["mint_bg"])
        self.assertEqual(self.app._nav_buttons["words"].cget("background"), PALETTE["sidebar"])
        self.assertEqual(self.app._nav_indicators["recent"].cget("background"), PALETTE["mint"])

        self.app._show_page("words")
        self.assertEqual(self.app._current_page, "words")
        self.assertEqual(self.app.words_tab.winfo_manager(), "pack")
        self.assertEqual(self.app.recent_tab.winfo_manager(), "")
        self.assertEqual(self.app._nav_buttons["words"].cget("background"), PALETTE["mint_bg"])
        self.assertEqual(self.app._nav_buttons["recent"].cget("background"), PALETTE["sidebar"])


if __name__ == "__main__":
    import unittest

    unittest.main()
