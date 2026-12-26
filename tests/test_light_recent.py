# coding: utf-8
"""浅色“最近输出”精修回归测试：布局、Pillow 复制按钮与共享有界资源缓存。"""

from __future__ import annotations

import time
import tkinter as tk
import unittest
from collections import OrderedDict
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import cw_history_ui as history_ui
from cw_history_ui import RecentOutputsPage

LIGHT_PALETTE = {
    "background": "#F8F7FB",
    "sidebar": "#F1EFF8",
    "panel": "#F8F7FB",
    "surface": "#FFFFFF",
    "surface_alt": "#F1EFF7",
    "hover": "#EFEBF8",
    "border": "#E5E1ED",
    "border_strong": "#D7D0E6",
    "text": "#292638",
    "muted": "#656176",
    "subtle": "#777187",
    "mint": "#7151D9",
    "mint_hover": "#7F63E0",
    "mint_pressed": "#5E40C4",
    "mint_bg": "#E8E2FD",
    "mint_text": "#5736B3",
    "ink": "#FFFFFF",
    "danger": "#D45454",
    "danger_bg": "#FBE9E9",
    "danger_hover": "#E36A6A",
    "danger_pressed": "#B84444",
    "warning": "#B7791F",
    "selection": "#DCD3FA",
    "selection_hover": "#CEC2F8",
    "row_alt": "#F6F4FA",
    "white": "#FFFFFF",
    "log_bg": "#FFFFFF",
}


class FakeManager:
    def __init__(self, root: tk.Tk, status: tk.Label) -> None:
        self.root = root
        self.status = status
        self._current_page = "recent"
        self.after_calls: list[tuple[int, object]] = []

    def _font(self, size: int = 10, weight: str = "normal") -> tuple:
        return ("Microsoft YaHei UI", size, weight)

    def after(self, ms: int, callback=None, *args):
        self.after_calls.append((ms, callback))
        return f"after-{len(self.after_calls)}"

    def after_cancel(self, _ident: str) -> None:
        pass

    def winfo_exists(self) -> int:
        return 1


class LightRecentTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = tk.Tk()
        self.root.geometry("720x520+30+30")
        self.addCleanup(self._destroy_root)
        self.status = tk.Label(self.root, text="就绪")
        self.status.pack(fill="x")
        self.manager = FakeManager(self.root, self.status)
        self.records: list[dict] = []
        self.saved_settings: list[dict] = []
        self._stack = ExitStack()
        self.addCleanup(self._stack.close)

        def fake_load(limit: int = 500):
            return [dict(item) for item in self.records]

        def fake_save(payload: dict):
            self.saved_settings.append(dict(payload))

        self._stack.enter_context(patch.object(history_ui, "load_outputs", side_effect=fake_load))
        self._stack.enter_context(patch.object(history_ui, "clear_outputs"))
        self._stack.enter_context(
            patch.object(history_ui, "load_settings", return_value={"remove_fillers": True}),
        )
        self._stack.enter_context(
            patch.object(history_ui, "save_settings", side_effect=fake_save),
        )
        self.page = RecentOutputsPage(self.root, self.manager, colors=LIGHT_PALETTE)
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

    def _button_event(self, item_id: str):
        data = self.page._button_items[item_id]
        return SimpleNamespace(
            x=(data["x1"] + data["x2"]) / 2,
            y=(data["y1"] + data["y2"]) / 2,
        )


class LightRecentLayoutTests(LightRecentTestBase):
    def test_light_cards_typography_whitespace_and_no_dense_borders(self):
        self._seed(("old", "较早一条输出", 100.0), ("new", "最新一条输出\n第二行", 200.0))
        self.page.refresh(force=True)
        self.root.update()

        self.assertEqual(self.page.cget("background"), LIGHT_PALETTE["background"])
        self.assertEqual(self.page.canvas.cget("background"), LIGHT_PALETTE["panel"])
        self.assertEqual(self.page.list_card._outline_color(), "")

        canvas = self.page.canvas
        text_items = canvas.find_withtag("cw_recent_text")
        self.assertEqual(len(text_items), 2)
        self.assertEqual(canvas.itemcget(text_items[0], "fill"), LIGHT_PALETTE["text"])
        self.assertIn("11", str(canvas.itemcget(text_items[0], "font")))

        time_items = canvas.find_withtag("cw_recent_time")
        self.assertEqual(len(time_items), 2)
        self.assertEqual(canvas.itemcget(time_items[0], "fill"), LIGHT_PALETTE["subtle"])
        self.assertNotEqual(
            canvas.itemcget(time_items[0], "fill"),
            canvas.itemcget(text_items[0], "fill"),
        )

        card_items = canvas.find_withtag("cw_recent_card")
        rectangles = [item for item in card_items if canvas.type(item) == "rectangle"]
        self.assertEqual(len(rectangles), 4)
        for item in rectangles:
            self.assertEqual(canvas.itemcget(item, "fill"), LIGHT_PALETTE["surface"])
            self.assertEqual(canvas.itemcget(item, "outline"), "")

        card_images = [item for item in card_items if canvas.type(item) == "image"]
        self.assertEqual(len(card_images), 8)
        self.assertEqual(
            len({canvas.itemcget(item, "image") for item in card_images}), 4,
        )

        layouts = list(self.page._item_layout.values())
        self.assertEqual(len(layouts), 2)
        self.assertGreater(layouts[0][1] - layouts[0][0], 0)
        self.assertGreater(layouts[1][0] - layouts[0][1], 0)

        button = self.page._button_items["new"]
        self.assertIsNotNone(button["img"])
        self.assertEqual(canvas.itemcget(button["text"], "text"), "复制")
        self.assertEqual(canvas.itemcget(button["text"], "fill"), LIGHT_PALETTE["mint_text"])
        self.assertAlmostEqual(button["x2"] - button["x1"], history_ui.COPY_BUTTON_W)
        self.assertAlmostEqual(button["y2"] - button["y1"], history_ui.COPY_BUTTON_H)

    @unittest.skipUnless(history_ui.PIL_AVAILABLE, "需要 Pillow 渲染复制按钮")
    def test_copy_button_pillow_gradient_shadow_icon_and_states(self):
        normal = history_ui._render_copy_button_pil("normal", LIGHT_PALETTE)
        hover = history_ui._render_copy_button_pil("hover", LIGHT_PALETTE)
        copied = history_ui._render_copy_button_pil("copied", LIGHT_PALETTE)
        self.assertIsNotNone(normal)
        self.assertEqual(
            normal.size,
            (
                history_ui.COPY_BUTTON_W + history_ui.COPY_SHADOW_PAD_X * 2,
                history_ui.COPY_BUTTON_H
                + history_ui.COPY_SHADOW_PAD_TOP
                + history_ui.COPY_SHADOW_PAD_BOTTOM,
            ),
        )
        self.assertEqual(normal.mode, "RGBA")

        pad_x = history_ui.COPY_SHADOW_PAD_X
        pad_top = history_ui.COPY_SHADOW_PAD_TOP
        width = history_ui.COPY_BUTTON_W
        height = history_ui.COPY_BUTTON_H

        def pixel(image, x, y):
            return image.getpixel((int(x), int(y)))

        sample_x = pad_x + width - 18
        normal_top = pixel(normal, sample_x, pad_top + 5)
        normal_bottom = pixel(normal, sample_x, pad_top + height - 5)
        self.assertGreater(sum(normal_top[:3]), sum(normal_bottom[:3]))
        self.assertGreater(normal_top[3], 200)

        hover_mid = pixel(hover, sample_x, pad_top + height // 2)
        normal_mid = pixel(normal, sample_x, pad_top + height // 2)
        self.assertNotEqual(normal_mid[:3], hover_mid[:3])

        shadow = pixel(copied, pad_x + width // 2, pad_top + height + 2)
        self.assertGreater(shadow[3], 0)

        copied_mid = pixel(copied, sample_x, pad_top + height // 2)
        self.assertGreater(copied_mid[2], copied_mid[0])
        self.assertGreater(copied_mid[0], copied_mid[1])
        self.assertLess(sum(copied_mid[:3]), sum(normal_mid[:3]))

        icon_left = pad_x + history_ui.COPY_ICON_LEFT
        icon_top = pad_top + (height - history_ui.COPY_ICON_SIZE) // 2
        white_icon_pixels = 0
        for x in range(icon_left, icon_left + history_ui.COPY_ICON_SIZE):
            for y in range(icon_top, icon_top + history_ui.COPY_ICON_SIZE):
                red, green, blue, alpha = pixel(copied, x, y)
                if alpha > 160 and min(red, green, blue) > 215:
                    white_icon_pixels += 1
        self.assertGreater(white_icon_pixels, 12)

    def test_filler_toggle_checked_uses_solid_purple_box_and_white_check(self):
        toggle = self.page.remove_fillers_toggle
        self.assertTrue(toggle.checked)
        self.assertEqual(
            toggle.itemcget(toggle.find_withtag("cw_filler_toggle_bg")[0], "fill"),
            LIGHT_PALETTE["mint_bg"],
        )
        self.assertEqual(
            toggle.itemcget(toggle.find_withtag("cw_filler_toggle_box")[0], "fill"),
            LIGHT_PALETTE["mint"],
        )
        self.assertEqual(
            toggle.itemcget(toggle.find_withtag("cw_filler_toggle_text")[0], "fill"),
            LIGHT_PALETTE["mint_text"],
        )
        check_ids = toggle.find_withtag("cw_filler_toggle_check")
        self.assertEqual(len(check_ids), 1)
        self.assertEqual(toggle.itemcget(check_ids[0], "fill"), LIGHT_PALETTE["ink"])

        width = max(1, toggle.winfo_width())
        height = max(1, toggle.winfo_height())
        toggle.event_generate("<ButtonPress-1>", x=width - 2, y=height // 2)
        toggle.event_generate("<ButtonRelease-1>", x=width - 2, y=height // 2)
        self.root.update_idletasks()
        self.assertFalse(toggle.checked)
        self.assertEqual(self.saved_settings[-1], {"remove_fillers": False})
        self.assertEqual(
            toggle.itemcget(toggle.find_withtag("cw_filler_toggle_bg")[0], "fill"),
            LIGHT_PALETTE["surface"],
        )
        self.assertEqual(
            toggle.itemcget(toggle.find_withtag("cw_filler_toggle_text")[0], "fill"),
            LIGHT_PALETTE["muted"],
        )
        self.assertFalse(toggle.find_withtag("cw_filler_toggle_check"))


class LightRecentPerformanceTests(LightRecentTestBase):
    def test_copy_hover_and_success_states_share_cached_images(self):
        self._seed(("a", "需要复制的输出", 100.0))
        self.page.refresh(force=True)
        self.root.update()
        canvas = self.page.canvas
        button = self.page._button_items["a"]
        normal_name = canvas.itemcget(button["img"], "image")

        self.page._on_canvas_motion(self._button_event("a"))
        self.assertEqual(canvas.itemcget(button["text"], "text"), "复制")
        hover_name = canvas.itemcget(button["img"], "image")
        self.assertNotEqual(hover_name, normal_name)
        self.assertEqual(
            canvas.itemcget(button["bg"], "fill"), LIGHT_PALETTE["mint_bg"],
        )
        self.assertEqual(
            canvas.itemcget(button["bg"], "outline"), LIGHT_PALETTE["mint"],
        )

        self.page._on_canvas_leave()
        self.assertEqual(canvas.itemcget(button["img"], "image"), normal_name)

        self.page._on_canvas_click(self._button_event("a"))
        self.assertEqual(self.root.clipboard_get(), "需要复制的输出")
        self.assertEqual(canvas.itemcget(button["text"], "text"), "已复制")
        self.assertEqual(canvas.itemcget(button["text"], "fill"), LIGHT_PALETTE["ink"])
        self.assertEqual(canvas.itemcget(button["bg"], "fill"), LIGHT_PALETTE["mint"])
        copied_name = canvas.itemcget(button["img"], "image")
        self.assertNotIn(copied_name, {normal_name, hover_name})

        token = self.page._copied_feedback["a"]
        self.page._expire_copy_feedback("a", token)
        self.assertEqual(canvas.itemcget(button["text"], "text"), "复制")
        self.assertEqual(canvas.itemcget(button["img"], "image"), normal_name)

        cache = history_ui._get_asset_cache(canvas)
        self.assertLessEqual(len(cache), 8)

    @unittest.skipUnless(history_ui.PIL_AVAILABLE, "需要 Pillow 渲染共享资源")
    def test_500_long_rows_reuse_small_sprites_and_bounded_cache(self):
        entries = [
            (
                f"id-{index:03d}",
                (f"第 {index:03d} 条很长的识别输出，用于验证卡片不会各自生成大图。\n" * 4),
                float(2000 + index),
            )
            for index in range(500)
        ]
        self._seed(*entries)
        started = time.perf_counter()
        self.page.refresh(force=True)
        self.root.update_idletasks()
        elapsed = time.perf_counter() - started

        self.assertEqual(len(self.page.displayed_ids), 500)
        self.assertLess(elapsed, 20.0)

        cache = history_ui._get_asset_cache(self.page.canvas)
        self.assertLessEqual(len(cache), history_ui.ASSET_CACHE_LIMIT)
        self.assertLessEqual(len(cache), 12)
        for value in cache.values():
            images = value if isinstance(value, tuple) else (value,)
            for photo in images:
                self.assertLessEqual(photo.width(), 128)
                self.assertLessEqual(photo.height(), 64)

        canvas = self.page.canvas
        copy_names = {
            canvas.itemcget(data["img"], "image")
            for data in self.page._button_items.values()
            if data.get("img") is not None
        }
        self.assertEqual(len(copy_names), 1)

        card_image_items = [
            item for item in canvas.find_withtag("cw_recent_card")
            if canvas.type(item) == "image"
        ]
        self.assertEqual(len(card_image_items), 500 * 4)
        self.assertEqual(
            len({canvas.itemcget(item, "image") for item in card_image_items}), 4,
        )

    def test_cache_is_lru_and_bounded(self):
        cache = OrderedDict()
        history_ui._cache_put(cache, "a", 1)
        history_ui._cache_put(cache, "b", 2)
        self.assertEqual(history_ui._cache_get(cache, "a"), 1)
        for index in range(history_ui.ASSET_CACHE_LIMIT - 1):
            history_ui._cache_put(cache, f"k-{index}", index)
        self.assertEqual(len(cache), history_ui.ASSET_CACHE_LIMIT)
        self.assertNotIn("b", cache)
        self.assertIn("a", cache)
        self.assertIn(f"k-{history_ui.ASSET_CACHE_LIMIT - 2}", cache)

    def test_source_has_no_hardcoded_machine_paths(self):
        source = Path(history_ui.__file__).read_text(encoding="utf-8")
        home = Path.home()
        for forbidden in {
            str(home),
            home.as_posix(),
            str(home).replace("\\", "\\\\"),
        }:
            self.assertNotIn(forbidden, source)
        self.assertNotRegex(
            source,
            r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]",
            "源码不应硬编码盘符路径",
        )


if __name__ == "__main__":
    unittest.main()
