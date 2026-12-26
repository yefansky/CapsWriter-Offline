# coding: utf-8
"""统一应用图标接入测试：Tk、任务栏、托盘与桌面快捷方式共用 cw-voice.ico。"""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

from core import app_icon
from core.runtime_settings import ROOT_DIR


ICON_FIXTURE = ROOT_DIR / "assets" / "icon.ico"


class IconPathTests(unittest.TestCase):
    def test_default_icon_is_shared_cw_voice_asset(self):
        self.assertEqual(app_icon.ICON_PATH, ROOT_DIR / "assets" / "cw-voice.ico")

    def test_app_user_model_id_constant(self):
        self.assertTrue(app_icon.APP_USER_MODEL_ID)
        self.assertIn("CapsWriter", app_icon.APP_USER_MODEL_ID)


class AppUserModelIdTests(unittest.TestCase):
    def test_sets_explicit_process_id_on_windows(self):
        shell32 = MagicMock()
        shell32.SetCurrentProcessExplicitAppUserModelID.return_value = 0
        with patch.object(app_icon, "sys", SimpleNamespace(platform="win32")), \
                patch.object(app_icon, "_shell32", return_value=shell32):
            result = app_icon.set_app_user_model_id("CapsWriter.Test")
        self.assertTrue(result)
        shell32.SetCurrentProcessExplicitAppUserModelID.assert_called_once_with("CapsWriter.Test")

    def test_reports_failure_when_hr_result_nonzero(self):
        shell32 = MagicMock()
        shell32.SetCurrentProcessExplicitAppUserModelID.return_value = 1
        with patch.object(app_icon, "sys", SimpleNamespace(platform="win32")), \
                patch.object(app_icon, "_shell32", return_value=shell32):
            self.assertFalse(app_icon.set_app_user_model_id("CapsWriter.Test"))

    def test_skips_on_non_windows(self):
        with patch.object(app_icon, "sys", SimpleNamespace(platform="linux")), \
                patch.object(app_icon, "_shell32") as shell32:
            self.assertFalse(app_icon.set_app_user_model_id())
        shell32.assert_not_called()


class TkIconTests(unittest.TestCase):
    def test_sets_iconbitmap_default(self):
        window = Mock()
        self.assertTrue(app_icon.apply_tk_icon(window, ICON_FIXTURE))
        window.iconbitmap.assert_called_once_with(default=str(ICON_FIXTURE))

    def test_missing_icon_does_not_touch_window(self):
        window = Mock()
        self.assertFalse(app_icon.apply_tk_icon(window, ROOT_DIR / "assets" / "missing.ico"))
        window.iconbitmap.assert_not_called()

    def test_window_error_is_ignored(self):
        window = Mock()
        window.iconbitmap.side_effect = RuntimeError("tk failed")
        self.assertFalse(app_icon.apply_tk_icon(window, ICON_FIXTURE))


class WindowsTaskbarIconTests(unittest.TestCase):
    def make_user32(self):
        user32 = MagicMock()
        user32.GetSystemMetrics.side_effect = lambda index: {
            app_icon.SM_CXICON: 32,
            app_icon.SM_CYICON: 32,
            app_icon.SM_CXSMICON: 16,
            app_icon.SM_CYSMICON: 16,
        }[index]
        user32.LoadImageW.side_effect = [101, 202]
        return user32

    def test_sends_big_and_small_icons_to_hwnd(self):
        user32 = self.make_user32()
        with patch.object(app_icon, "sys", SimpleNamespace(platform="win32")), \
                patch.object(app_icon, "_user32", return_value=user32):
            result = app_icon.set_windows_taskbar_icon(hwnd=555, icon_path=ICON_FIXTURE)
        self.assertTrue(result)
        self.assertEqual(user32.LoadImageW.call_args_list, [
            call(None, str(ICON_FIXTURE), app_icon.IMAGE_ICON, 32, 32, app_icon.LR_LOADFROMFILE),
            call(None, str(ICON_FIXTURE), app_icon.IMAGE_ICON, 16, 16, app_icon.LR_LOADFROMFILE),
        ])
        self.assertEqual(user32.SendMessageW.call_args_list, [
            call(555, app_icon.WM_SETICON, app_icon.ICON_BIG, 101),
            call(555, app_icon.WM_SETICON, app_icon.ICON_SMALL, 202),
        ])

    def test_resolves_tk_top_level_parent_window(self):
        window = Mock()
        window.winfo_id.return_value = 111
        user32 = self.make_user32()
        user32.GetParent.return_value = 222
        with patch.object(app_icon, "sys", SimpleNamespace(platform="win32")), \
                patch.object(app_icon, "_user32", return_value=user32):
            result = app_icon.set_windows_taskbar_icon(window, icon_path=ICON_FIXTURE)
        self.assertTrue(result)
        user32.GetParent.assert_called_once_with(111)
        self.assertEqual(user32.SendMessageW.call_args_list[0], call(222, app_icon.WM_SETICON, app_icon.ICON_BIG, 101))

    def test_falls_back_to_winfo_id_when_no_parent(self):
        window = Mock()
        window.winfo_id.return_value = 111
        user32 = MagicMock()
        user32.GetParent.return_value = 0
        with patch.object(app_icon, "_user32", return_value=user32):
            self.assertEqual(app_icon._window_hwnd(window), 111)

    def test_missing_icon_returns_false_before_loading(self):
        user32 = self.make_user32()
        with patch.object(app_icon, "sys", SimpleNamespace(platform="win32")), \
                patch.object(app_icon, "_user32", return_value=user32):
            self.assertFalse(app_icon.set_windows_taskbar_icon(
                hwnd=555, icon_path=ROOT_DIR / "assets" / "missing.ico",
            ))
        user32.assert_not_called()


class TrayIconTests(unittest.TestCase):
    def test_loads_same_ico_as_rgba_image(self):
        fake_image = MagicMock()
        converted = MagicMock()
        copied = object()
        converted.copy.return_value = copied
        fake_image.convert.return_value = converted
        with patch("PIL.Image.open", return_value=fake_image) as image_open:
            result = app_icon.load_tray_image(ICON_FIXTURE)
        self.assertIs(result, copied)
        image_open.assert_called_once_with(ICON_FIXTURE)
        fake_image.convert.assert_called_once_with("RGBA")
        fake_image.close.assert_called_once()

    def test_missing_icon_returns_none(self):
        self.assertIsNone(app_icon.load_tray_image(ROOT_DIR / "assets" / "missing.ico"))

    def test_real_icon_loads_with_pillow(self):
        image = app_icon.load_tray_image(ICON_FIXTURE)
        self.assertIsNotNone(image)
        self.assertEqual(image.mode, "RGBA")
        self.assertGreater(image.width, 0)
        self.assertGreater(image.height, 0)
        image.close()


class ManagerWiringTests(unittest.TestCase):
    def test_main_sets_app_user_model_id_before_parsing_arguments(self):
        source = (ROOT_DIR / "start_manager.py").read_text(encoding="utf-8")
        main_body = source[source.index("def main() -> None:"):]
        self.assertIn("set_app_user_model_id()", main_body)
        self.assertLess(main_body.index("set_app_user_model_id()"), main_body.index("argparse.ArgumentParser()"))
        self.assertIn("apply_tk_icon(self)", source)
        self.assertIn("set_windows_taskbar_icon(self)", source)
        self.assertIn("load_tray_image()", source)
        self.assertNotIn("Image.new(\"RGBA\"", source)

    def test_shortcut_script_uses_shared_icon_and_pythonw_or_exe(self):
        script = (ROOT_DIR / "scripts" / "install_desktop_shortcut.ps1").read_text(encoding="utf-8")
        self.assertIn(r"assets\cw-voice.ico", script)
        self.assertIn("pythonw.exe", script)
        self.assertIn("start_manager.py", script)
        self.assertIn("start_manager.exe", script)
        self.assertIn("--restart", script)
        self.assertIn("GetFullPath", script)
        self.assertNotIn("$env:ComSpec", script)
        self.assertNotIn("$runScript", script)


if __name__ == "__main__":
    unittest.main()
