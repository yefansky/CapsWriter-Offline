# coding: utf-8
"""音频流恢复、缓存清理、限频重建与静音/录音兼容的独立回归测试。"""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

import core.client.audio.stream as stream_module
from core.client.audio.device_events import AudioEndpointEvent, DEVICE_STATE_UNPLUGGED
from core.client.audio.stream import AudioStreamManager


class FakeClock:
    def __init__(self, now=100.0):
        self.now = now

    def monotonic(self):
        return self.now

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


class ImmediateLoop:
    """测试用事件循环：同步执行回调，避免启动真实线程。"""

    def is_running(self):
        return False

    def call_soon_threadsafe(self, func, *args):
        func(*args)

    def call_soon(self, func, *args):
        func(*args)


class FakeState:
    def __init__(self):
        self.recording = False
        self.stream = None
        self.queue_in = asyncio.Queue()


class FakeApp:
    def __init__(self):
        self.state = FakeState()
        self.loop = ImmediateLoop()
        self.managed = True


class FakeInputStream:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.started = False
        self.closed = False

    def start(self):
        self.started = True

    def close(self):
        self.closed = True


class StreamFactory:
    def __init__(self):
        self.instances = []

    def __call__(self, **kwargs):
        stream = FakeInputStream(**kwargs)
        self.instances.append(stream)
        return stream


DEFAULT_DEVICE = {
    "index": 8,
    "name": "DJI Mic 2",
    "hostapi": 0,
    "max_input_channels": 2,
    "endpoint_id": "dji-endpoint",
}


def drain_queue(queue):
    items = []
    while True:
        try:
            items.append(queue.get_nowait())
        except asyncio.QueueEmpty:
            return items


class AudioStreamRecoveryTests(unittest.TestCase):
    def setUp(self):
        logger_patcher = patch.object(stream_module, "logger")
        self.logger = logger_patcher.start()
        self.addCleanup(logger_patcher.stop)

        self.clock = FakeClock(100.0)
        time_patcher = patch.object(stream_module, "time", self.clock)
        time_patcher.start()
        self.addCleanup(time_patcher.stop)

        remote_patcher = patch.object(stream_module, "is_remote_session", return_value=False)
        remote_patcher.start()
        self.addCleanup(remote_patcher.stop)

        self.app = FakeApp()
        self.manager = AudioStreamManager(self.app)

    def start_fake_stream(self, manager=None):
        manager = manager or self.manager
        factory = StreamFactory()
        patches = [
            patch.object(stream_module, "input_candidates", return_value=[dict(DEFAULT_DEVICE)]),
            patch.object(stream_module.sd, "InputStream", factory),
            patch.object(stream_module.sd, "WasapiSettings", Mock()),
        ]
        for item in patches:
            item.start()
        try:
            stream = manager.start()
        finally:
            for item in reversed(patches):
                item.stop()
        return stream, factory

    def test_finished_callback_only_queues_and_monitor_reopens_once(self):
        stream, _ = self.start_fake_stream()
        self.assertIsNotNone(stream)
        self.manager._monitor_wake = Mock()
        self.manager.reopen = Mock(return_value=Mock())

        self.manager._on_stream_finished()
        self.manager._on_stream_finished()

        self.manager.reopen.assert_not_called()
        self.assertIn("音频流意外结束", self.manager._pending_reopen_reason)

        self.manager._monitor_stop = Mock()
        self.manager._monitor_stop.is_set.side_effect = [False, False, True]
        self.manager._monitor_devices()

        self.manager.reopen.assert_called_once()

    def test_callback_heartbeat_tracks_silence_and_rejects_no_callbacks(self):
        stream, _ = self.start_fake_stream()
        callback = stream.kwargs["callback"]
        silent = np.zeros((2400, 2), dtype="float32")
        status = SimpleNamespace(input_overflow=False)

        self.clock.now += 0.1
        self.app.state.recording = False
        callback(silent, 2400, {}, status)
        self.assertEqual(self.manager._last_callback_monotonic, self.clock.now)
        self.assertEqual(self.app.state.queue_in.qsize(), 0)

        self.clock.now += 0.1
        self.app.state.recording = True
        callback(silent, 2400, {}, status)
        self.assertEqual(self.manager._last_callback_monotonic, self.clock.now)
        self.assertEqual(self.app.state.queue_in.qsize(), 1)
        self.manager.reopen = Mock()
        self.clock.now += self.manager.CALLBACK_STALL_SECONDS - 0.05
        self.assertFalse(self.manager._stream_stalled())

        self.clock.now += 0.1
        self.assertTrue(self.manager._stream_stalled())
        self.manager.reopen.assert_not_called()

    def test_no_callback_monitor_requests_safe_rebuild(self):
        self.start_fake_stream()
        self.manager.reopen = Mock(return_value=Mock())
        self.manager._monitor_wake = Mock()
        self.manager._monitor_stop = Mock()
        self.manager._monitor_stop.is_set.side_effect = [False, False, True]
        self.clock.now += self.manager.CALLBACK_STALL_SECONDS + 0.1

        self.manager._monitor_devices()

        self.manager.reopen.assert_called_once()
        logged = " ".join(str(call.args) for call in self.logger.warning.call_args_list)
        self.assertIn("无回调", logged)

    def test_overflow_callback_clears_stale_cache_and_defers_rebuild(self):
        self.start_fake_stream()
        self.manager.reopen = Mock()
        stale = {
            "type": "data",
            "time": 1.0,
            "data": np.zeros((10, 1), dtype="float32"),
            "_epoch": self.manager.stream_epoch - 1,
            "_mono": self.clock.now,
        }
        self.app.state.queue_in.put_nowait(stale)
        callback = self.app.state.stream.kwargs["callback"]

        callback(
            np.zeros((2400, 2), dtype="float32"),
            2400,
            {},
            SimpleNamespace(input_overflow=True),
        )

        self.manager.reopen.assert_not_called()
        self.assertIn("input overflow", self.manager._pending_reopen_reason)
        self.assertEqual(drain_queue(self.app.state.queue_in), [])
        self.assertGreaterEqual(self.manager._dropped_audio_chunks, 1)

    def test_reopen_waits_for_recording_end_and_clears_old_cache(self):
        old_stream = FakeInputStream()
        self.app.state.stream = old_stream
        self.manager._running = True
        self.manager._device_identity = (8, "DJI Mic 2", 0, "dji-endpoint")
        self.app.state.recording = True
        stale = {
            "type": "data",
            "time": 1.0,
            "data": np.zeros((10, 1), dtype="float32"),
            "_epoch": self.manager.stream_epoch,
            "_mono": self.clock.now,
        }
        self.app.state.queue_in.put_nowait(stale)

        factory = StreamFactory()
        with (
            patch.object(stream_module, "input_candidates", return_value=[dict(DEFAULT_DEVICE)]),
            patch.object(stream_module.sd, "InputStream", factory),
            patch.object(stream_module.sd, "WasapiSettings", Mock()),
        ):
            result = self.manager.reopen()
            self.assertIs(result, old_stream)
            self.assertFalse(old_stream.closed)
            self.assertEqual(factory.instances, [])
            self.assertIn("当前正在录音", self.manager._pending_reopen_reason)

            self.app.state.recording = False
            self.assertTrue(self.manager._process_pending_reopen())
            self.assertTrue(old_stream.closed)
            self.assertEqual(len(factory.instances), 1)
            self.assertTrue(self.manager._running)

        self.assertEqual(drain_queue(self.app.state.queue_in), [])

    def test_prune_drops_stale_and_aged_frames_and_caps_backlog(self):
        self.manager._stream_epoch = 2
        queue = self.app.state.queue_in
        queue.put_nowait({"type": "begin", "time": 1.0, "data": None})
        queue.put_nowait({
            "type": "data", "time": 1.0, "data": np.zeros((1, 1)),
            "_epoch": 1, "_mono": 100.0,
        })
        queue.put_nowait({
            "type": "data", "time": 2.0, "data": np.zeros((1, 1)),
            "_epoch": 2, "_mono": 100.0 - self.manager.MAX_QUEUED_AUDIO_AGE_SECONDS - 1,
        })
        queue.put_nowait({
            "type": "data", "time": 3.0, "data": np.zeros((1, 1)),
            "_epoch": 2, "_mono": 100.0,
        })

        self.assertEqual(self.manager._prune_audio_queue("test"), 2)
        items = drain_queue(queue)
        self.assertEqual([item["type"] for item in items], ["begin", "data"])
        self.assertEqual(items[1]["time"], 3.0)

        # 存在 finish 时保留当前收尾录音的数据，避免丢掉最后一段。
        queue.put_nowait({
            "type": "data", "time": 4.0, "data": np.zeros((1, 1)),
            "_epoch": 1, "_mono": 100.0,
        })
        queue.put_nowait({"type": "finish", "time": 5.0, "data": None})
        self.assertEqual(self.manager._prune_audio_queue("test"), 0)
        self.assertEqual(len(drain_queue(queue)), 2)

        # 超长积压只保留最新数据，控制消息保留。
        queue = asyncio.Queue()
        self.app.state.queue_in = queue
        queue.put_nowait({"type": "begin", "time": 0.0, "data": None})
        total = self.manager.MAX_QUEUED_AUDIO_CHUNKS + 5
        for index in range(total):
            queue.put_nowait({
                "type": "data",
                "time": float(index),
                "data": np.zeros((1, 1)),
                "_epoch": 2,
                "_mono": 100.0,
            })
        dropped = self.manager._prune_audio_queue("backlog")
        self.assertEqual(dropped, 5)
        items = drain_queue(queue)
        self.assertEqual(len([i for i in items if i["type"] == "data"]),
                         self.manager.MAX_QUEUED_AUDIO_CHUNKS)
        self.assertEqual(items[0]["type"], "begin")
        self.assertEqual(items[-1]["time"], float(total - 1))

    def test_reopen_requests_are_coalesced_and_throttled(self):
        self.app.state.recording = False
        factory = StreamFactory()
        with (
            patch.object(stream_module, "input_candidates", return_value=[dict(DEFAULT_DEVICE)]),
            patch.object(stream_module.sd, "InputStream", factory),
            patch.object(stream_module.sd, "WasapiSettings", Mock()),
        ):
            self.manager._request_reopen("原因一")
            self.manager._request_reopen("原因二")
            self.manager._request_reopen("原因三")
            self.assertTrue(self.manager._process_pending_reopen())
            self.assertEqual(len(factory.instances), 1)
            first = factory.instances[0]

            # 冷却期内再次请求只合并，不立即重开。
            self.clock.now += 0.1
            self.manager._request_reopen("短时间重复事件")
            self.assertFalse(self.manager._process_pending_reopen())
            self.assertEqual(len(factory.instances), 1)
            self.assertFalse(first.closed)

            # 冷却结束后执行合并后的那一次重建。
            self.clock.now += self.manager.REOPEN_COOLDOWN_SECONDS
            self.assertTrue(self.manager._process_pending_reopen())
            self.assertEqual(len(factory.instances), 2)
            self.assertTrue(first.closed)

    def test_endpoint_removal_stops_when_idle_but_defers_during_recording(self):
        self.start_fake_stream()
        old_stream = self.app.state.stream
        self.manager._enqueue_audio_endpoint_event(
            AudioEndpointEvent("removed", DEFAULT_DEVICE["endpoint_id"])
        )
        self.clock.now += 0.1
        self.manager._drain_audio_endpoint_events()

        self.assertTrue(old_stream.closed)
        self.assertFalse(self.manager._running)
        self.assertIsNone(self.app.state.stream)

        self.app = FakeApp()
        self.manager = AudioStreamManager(self.app)
        self.start_fake_stream()
        active_stream = self.app.state.stream
        self.app.state.recording = True
        self.manager._enqueue_audio_endpoint_event(
            AudioEndpointEvent(
                "state_changed",
                DEFAULT_DEVICE["endpoint_id"],
                state_id=DEVICE_STATE_UNPLUGGED,
            )
        )
        self.manager._drain_audio_endpoint_events()

        self.assertFalse(active_stream.closed)
        self.assertTrue(self.manager._running)
        self.assertIn("录音结束后", self.manager._pending_reopen_reason)

    def test_remote_session_change_still_reopens(self):
        self.manager._remote_session = False
        self.manager._monitor_wake = Mock()
        self.manager._monitor_stop = Mock()
        self.manager._monitor_stop.is_set.side_effect = [False, False, True]
        self.manager.reopen = Mock()
        with patch.object(stream_module, "is_remote_session", return_value=True):
            self.manager._monitor_devices()
        self.manager.reopen.assert_called_once()


    def test_next_monitor_delay_positive_when_endpoint_ready_during_recording(self):
        self.start_fake_stream()
        self.manager._endpoint_watcher = object()
        self.manager._pending_reconnects["dji-endpoint"] = self.clock.now - 0.1
        self.app.state.recording = True

        delay = self.manager._next_monitor_delay()

        self.assertGreater(delay, 0.0)
        self.assertLessEqual(delay, 1.0)

    def test_next_monitor_delay_positive_when_stalled_pending_reopen_recording(self):
        self.start_fake_stream()
        self.app.state.recording = True
        self.clock.now += self.manager.CALLBACK_STALL_SECONDS + 0.5
        self.manager._pending_reopen_reason = "等待录音结束后重建"

        delay = self.manager._next_monitor_delay()

        self.assertGreater(delay, 0.0)
        self.assertLessEqual(delay, self.manager.RECORDING_REOPEN_POLL_SECONDS)

    def test_next_monitor_delay_positive_when_stalled_pending_reopen_in_cooldown(self):
        self.start_fake_stream()
        self.clock.now += self.manager.CALLBACK_STALL_SECONDS + 0.5
        self.manager._last_reopen_monotonic = self.clock.now
        self.manager._pending_reopen_reason = "冷却期内等待重建"

        delay = self.manager._next_monitor_delay()

        self.assertGreater(delay, 0.0)
        self.assertAlmostEqual(delay, self.manager.REOPEN_COOLDOWN_SECONDS)

    def test_next_monitor_delay_retries_missing_device_within_one_second_and_keeps_backoff(self):
        self.assertFalse(self.manager._running)
        delay = self.manager._next_monitor_delay()
        self.assertGreater(delay, 0.0)
        self.assertLessEqual(delay, 1.0)

        self.manager._note_start_failure()
        self.manager._note_start_failure()
        self.manager._note_start_failure()
        delay = self.manager._next_monitor_delay()
        self.assertAlmostEqual(delay, 2.0)


if __name__ == "__main__":
    unittest.main()
