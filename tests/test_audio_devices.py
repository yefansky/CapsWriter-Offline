"""系统默认麦克风选择回归测试，不需要真实录音设备。"""
import importlib.util
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("audio_devices_under_test", Path(__file__).resolve().parents[1] / "core/client/audio/devices.py")
d = importlib.util.module_from_spec(spec)
spec.loader.exec_module(d)


def mic(index, name, host=1, channels=2):
    return dict(index=index, name=name, hostapi=host, max_input_channels=channels)


class DefaultMicTests(unittest.TestCase):
    def setUp(self):
        self.patches = [
            patch.object(d.os, "name", "nt"),
            patch.object(d, "windows_default_input", return_value=("wireless-id", "Wireless Mic Rx")),
            patch.object(d.sd, "query_hostapis", return_value=[{"name": "MME"}, {"name": "Windows WASAPI"}]),
            patch.object(d.sd, "query_devices", return_value=[mic(1, "Insta360 Link 2", 0), mic(4, "Insta360 Link 2"), mic(5, "Wireless Mic Rx")]),
            patch.object(d, "refresh_portaudio_devices"),
        ]
        self.mocks = [p.start() for p in self.patches]
        self.addCleanup(lambda: [p.stop() for p in reversed(self.patches)])

    def test_system_default_beats_first_and_communications_mic(self):
        self.assertEqual([x["index"] for x in d.input_candidates()], [5])

    def test_changed_default_is_read_without_portaudio_refresh(self):
        self.assertEqual(d.preferred_input_device()["index"], 5)
        self.mocks[1].return_value = ("camera-id", "Insta360 Link 2")
        self.assertEqual(d.preferred_input_device()["index"], 4)
        self.mocks[4].assert_not_called()

    def test_missing_default_never_falls_back(self):
        self.mocks[1].return_value = ("gone-id", "Unplugged")
        self.assertIsNone(d.preferred_input_device())
        self.mocks[4].assert_not_called()

    def test_default_query_failure_never_falls_back(self):
        self.mocks[1].side_effect = RuntimeError("no default endpoint")
        self.assertEqual(d.input_candidates(refresh_if_empty=False), [])

    def test_duplicate_endpoint_names_do_not_guess(self):
        self.mocks[3].return_value = [mic(5, "Wireless Mic Rx"), mic(6, "Wireless Mic Rx")]
        self.assertEqual(d.input_candidates(refresh_if_empty=False), [])

    def test_mme_truncated_name_does_not_match(self):
        self.mocks[3].return_value = [mic(1, "Wireless Mic Rx", 0), mic(5, "Wireless Mic")]
        self.assertEqual(d.input_candidates(refresh_if_empty=False), [])

    def test_output_is_not_a_microphone(self):
        self.mocks[3].return_value = [mic(5, "Wireless Mic Rx", channels=0)]
        self.assertEqual(d.input_candidates(refresh_if_empty=False), [])

    def test_remote_default_is_respected(self):
        self.mocks[1].return_value = ("rdp-id", "Remote Audio")
        self.mocks[3].return_value = [mic(5, "Remote Audio")]
        self.assertEqual(d.preferred_input_device()["endpoint_id"], "rdp-id")

    def test_user_selected_line_input_is_respected(self):
        self.mocks[1].return_value = ("line-id", "Line Input")
        self.mocks[3].return_value = [mic(5, "Line Input")]
        self.assertEqual(d.preferred_input_device()["index"], 5)

    def test_refresh_retries_missing_cached_endpoint(self):
        self.mocks[3].side_effect = [[], [mic(8, "Wireless Mic Rx")]]
        self.assertEqual(d.input_candidates()[0]["index"], 8)
        self.mocks[4].assert_called_once()


if __name__ == "__main__":
    unittest.main()
