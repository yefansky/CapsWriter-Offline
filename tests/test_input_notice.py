# coding: utf-8
"""输入静音提示：日志标记识别、顶部状态复用与托盘限频通知。"""

import unittest
from unittest.mock import Mock, patch

from start_manager import (
    CapsWriterManager,
    input_device_identity,
    input_log_markers,
    input_silent_notice_text,
    microphone_status_text,
)

SILENT_LINE = (
    "12:34:56.789 WARNING [        recorder.py:321] "
    "CW_INPUT_SILENT peak=0.00012 rms=0.00004"
)
SIGNAL_LINE = (
    "12:34:58.123 INFO  [        recorder.py:323] "
    "CW_INPUT_SIGNAL peak=0.12345 rms=0.04567"
)
LOCAL_DEVICE = {"index": 1, "name": "Wireless Mic Rx", "max_input_channels": 2, "endpoint_id": "mic-1"}
REMOTE_DEVICE = {"index": 2, "name": "Remote Audio", "max_input_channels": 2, "endpoint_id": "rdp-1"}


def make_manager() -> CapsWriterManager:
    """绕过 Tk 主循环构造只承载提示状态的管理器实例。"""
    manager = object.__new__(CapsWriterManager)
    manager.input_enabled = True
    manager.mic_status = Mock()
    manager._tray_icon = Mock()
    manager._last_log_text = ""
    manager.log_view = Mock()
    manager.log_view.tag_ranges.return_value = ()
    manager.log_view.yview.return_value = (0.0, 1.0)
    manager.focus_get = Mock(return_value=None)
    manager.after = Mock()
    manager.winfo_exists = Mock(return_value=False)
    manager._read_log_tail = Mock()
    return manager


def initialize_baseline(manager: CapsWriterManager, client_log: str = "") -> None:
    manager._process_input_log(client_log)


class InputMarkerParsingTests(unittest.TestCase):
    def test_parses_only_recorder_message_prefix_markers(self):
        markers = input_log_markers("\n".join([SILENT_LINE, SIGNAL_LINE]))
        self.assertEqual([kind for _line, kind in markers], ["silent", "signal"])

    def test_user_text_and_other_modules_cannot_trigger_marker(self):
        user_text_log = "\n".join(
            [
                "12:34:56.789 INFO  [ result_processor.py:193] 用户说 "
                "CW_INPUT_SILENT peak=0.00012 rms=0.00004",
                "12:34:56.789 WARNING [        recorder.py:321] 识别文本提到 "
                "CW_INPUT_SILENT peak=0.00012 rms=0.00004",
            ]
        )
        self.assertEqual(input_log_markers(user_text_log), [])

    def test_notice_text_distinguishes_remote_audio(self):
        remote_text = input_silent_notice_text(REMOTE_DEVICE)
        local_text = input_silent_notice_text(LOCAL_DEVICE)
        self.assertIn("未收到声音", remote_text)
        self.assertIn("手边电脑", remote_text)
        self.assertIn("麦克风电源或静音", remote_text)
        self.assertIn("未收到声音", local_text)
        self.assertIn("麦克风电源或静音", local_text)
        self.assertNotIn("手边电脑", local_text)

    def test_device_identity_prefers_endpoint_id(self):
        self.assertEqual(input_device_identity(LOCAL_DEVICE), ("endpoint", "mic-1"))
        self.assertEqual(input_device_identity(None), None)


class InputNoticeBehaviorTests(unittest.TestCase):
    def test_startup_old_marker_is_baseline_and_new_marker_notifies_once(self):
        manager = make_manager()
        with patch("start_manager.preferred_input_device", return_value=dict(LOCAL_DEVICE)):
            initialize_baseline(manager, SILENT_LINE)
            manager._tray_icon.notify.assert_not_called()
            manager.mic_status.configure.assert_not_called()

            manager._process_input_log("\n".join([SILENT_LINE]))
            manager._tray_icon.notify.assert_not_called()

            manager._process_input_log("\n".join([SILENT_LINE, SILENT_LINE.replace("321", "322")]))
            manager._tray_icon.notify.assert_called_once()
            manager.mic_status.configure.assert_called_with(
                text=input_silent_notice_text(LOCAL_DEVICE),
                style="MicOffline.TLabel",
            )

    def test_duplicate_log_refresh_does_not_repeat_notification(self):
        manager = make_manager()
        with patch("start_manager.preferred_input_device", return_value=dict(LOCAL_DEVICE)):
            initialize_baseline(manager)
            manager._process_input_log(SILENT_LINE)
            manager._process_input_log(SILENT_LINE)
        self.assertEqual(manager._tray_icon.notify.call_count, 1)

    def test_remote_audio_silent_notice_mentions_local_computer(self):
        manager = make_manager()
        manager._input_device = dict(REMOTE_DEVICE)
        manager._input_device_key = input_device_identity(REMOTE_DEVICE)
        initialize_baseline(manager)
        manager._process_input_log(SILENT_LINE)
        expected = input_silent_notice_text(REMOTE_DEVICE)
        self.assertIn("未收到声音", expected)
        self.assertIn("手边电脑", expected)
        self.assertIn("麦克风电源或静音", expected)
        manager.mic_status.configure.assert_called_with(text=expected, style="MicOffline.TLabel")
        manager._tray_icon.notify.assert_called_once_with(expected, "CapsWriter 麦克风提示")

    def test_tray_notification_is_rate_limited_for_thirty_seconds(self):
        manager = make_manager()
        manager._input_device = dict(LOCAL_DEVICE)
        manager._input_device_key = input_device_identity(LOCAL_DEVICE)
        initialize_baseline(manager)
        with patch("start_manager.time.monotonic", side_effect=[1000.0, 1010.0, 1031.0]):
            manager._process_input_log(SILENT_LINE)
            manager._process_input_log(SILENT_LINE.replace("12:34:56", "12:34:57"))
            manager._process_input_log(SILENT_LINE.replace("12:34:56", "12:34:59"))
        self.assertEqual(manager._tray_icon.notify.call_count, 2)

    def test_normal_signal_restores_device_status(self):
        manager = make_manager()
        manager._input_device = dict(LOCAL_DEVICE)
        manager._input_device_key = input_device_identity(LOCAL_DEVICE)
        initialize_baseline(manager)
        manager._process_input_log(SILENT_LINE)
        manager._process_input_log("\n".join([SILENT_LINE, SIGNAL_LINE]))
        manager.mic_status.configure.assert_called_with(
            text=microphone_status_text(LOCAL_DEVICE),
            style="MicOnline.TLabel",
        )
        self.assertFalse(manager._input_notice_active)

    def test_missing_tray_or_notify_error_does_not_break_notice(self):
        manager = make_manager()
        manager._input_device = dict(LOCAL_DEVICE)
        manager._input_device_key = input_device_identity(LOCAL_DEVICE)
        manager._tray_icon = None
        initialize_baseline(manager)
        manager._process_input_log(SILENT_LINE)
        self.assertTrue(manager._input_notice_active)

        manager._tray_icon = Mock()
        manager._tray_icon.notify.side_effect = RuntimeError("shell busy")
        manager._input_notice_last_notified = None
        manager._process_input_log(SILENT_LINE.replace("12:34:56", "12:34:57"))
        self.assertTrue(manager._input_notice_active)

    def test_notification_does_not_focus_or_show_window(self):
        manager = make_manager()
        manager.show_window = Mock()
        manager.focus_force = Mock()
        manager.lift = Mock()
        manager.deiconify = Mock()
        manager._input_device = dict(LOCAL_DEVICE)
        manager._input_device_key = input_device_identity(LOCAL_DEVICE)
        initialize_baseline(manager)
        manager._process_input_log(SILENT_LINE)
        manager._tray_icon.notify.assert_called_once()
        manager.show_window.assert_not_called()
        manager.focus_force.assert_not_called()
        manager.lift.assert_not_called()
        manager.deiconify.assert_not_called()


class InputNoticeDeviceTests(unittest.TestCase):
    def test_device_switch_clears_old_silent_notice(self):
        manager = make_manager()
        manager._input_device = dict(LOCAL_DEVICE)
        manager._input_device_key = input_device_identity(LOCAL_DEVICE)
        initialize_baseline(manager)
        manager._process_input_log(SILENT_LINE)
        self.assertTrue(manager._input_notice_active)
        with patch("start_manager.preferred_input_device", return_value=dict(REMOTE_DEVICE)):
            manager.refresh_microphone_status()
        self.assertFalse(manager._input_notice_active)
        manager.mic_status.configure.assert_called_with(
            text=microphone_status_text(REMOTE_DEVICE),
            style="MicOnline.TLabel",
        )

    def test_disconnect_clears_old_silent_notice(self):
        manager = make_manager()
        manager._input_device = dict(LOCAL_DEVICE)
        manager._input_device_key = input_device_identity(LOCAL_DEVICE)
        initialize_baseline(manager)
        manager._process_input_log(SILENT_LINE)
        with patch("start_manager.preferred_input_device", return_value=None):
            manager.refresh_microphone_status()
        self.assertFalse(manager._input_notice_active)
        text = manager.mic_status.configure.call_args.kwargs["text"]
        self.assertIn("未连接", text)
        self.assertNotIn("静音：请检查", text)

    def test_existing_refresh_logs_detects_new_marker_after_baseline(self):
        manager = make_manager()
        manager._input_device = dict(LOCAL_DEVICE)
        manager._input_device_key = input_device_identity(LOCAL_DEVICE)
        manager._read_log_tail = Mock(
            side_effect=[
                SILENT_LINE,
                "服务端旧日志",
                "\n".join([SILENT_LINE, SIGNAL_LINE]),
                "服务端新日志",
            ]
        )
        manager.refresh_logs()
        manager._tray_icon.notify.assert_not_called()
        manager.refresh_logs()
        manager.mic_status.configure.assert_called_with(
            text=microphone_status_text(LOCAL_DEVICE),
            style="MicOnline.TLabel",
        )
        self.assertFalse(manager._input_notice_active)
        manager._tray_icon.notify.assert_not_called()

        manager._read_log_tail = Mock(
            side_effect=[
                "\n".join([SILENT_LINE, SIGNAL_LINE, SILENT_LINE.replace("12:34:56", "12:35:01")]),
                "服务端新日志2",
            ]
        )
        manager.refresh_logs()
        manager._tray_icon.notify.assert_called_once()
        self.assertTrue(manager._input_notice_active)


if __name__ == "__main__":
    unittest.main()
