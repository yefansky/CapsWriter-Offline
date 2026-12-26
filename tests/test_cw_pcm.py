"""合成信号校验 48 kHz -> 16 kHz 降采样、双声道混合与录音缓存状态。"""

from __future__ import annotations

import asyncio
import base64
import importlib.util
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np


ROOT = Path(__file__).resolve().parents[1]
RECORDER_PATH = ROOT / "core/client/audio/recorder.py"


class _FakeConfig:
    threshold = 0.3
    save_audio = False
    mic_seg_duration = 60
    mic_seg_overlap = 4
    context = ''
    language = 'auto'


class _FakeConsole:
    def print(self, *args, **kwargs):
        return None


class _FakeAudioMessage:
    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


class _FakeWebSocketManager:
    is_connected = False

    async def send(self, message):
        return False


class _FakeFileManager:
    instances: list = []

    def __init__(self):
        self.created = None
        self.writes = []
        self.write_before_create = False
        self.finish_count = 0
        _FakeFileManager.instances.append(self)

    def create(self, channels, time_start):
        self.created = (channels, time_start)
        return Path("synthetic-audio.wav"), self

    def write(self, data):
        if self.created is None:
            self.write_before_create = True
        self.writes.append(np.array(data, copy=True))

    def finish(self):
        self.finish_count += 1
        return Path("synthetic-audio.wav")


def _load_recorder_module():
    """加载 recorder.py，隔离配置、日志和文件系统依赖。"""
    fake_logger = types.ModuleType("core.client.audio.logger")
    for method in ("debug", "info", "warning", "error"):
        setattr(fake_logger, method, lambda *args, **kwargs: None)

    fake_config = types.ModuleType("config_client")
    fake_config.ClientConfig = _FakeConfig

    fake_state = types.ModuleType("core.client.state")
    fake_state.console = _FakeConsole()

    fake_file_manager = types.ModuleType("core.client.audio.file_manager")
    fake_file_manager.AudioFileManager = _FakeFileManager

    fake_connection = types.ModuleType("core.client.connection")
    fake_connection.WebSocketManager = _FakeWebSocketManager

    fake_protocol = types.ModuleType("core.protocol")
    fake_protocol.AudioMessage = _FakeAudioMessage

    fake_websockets = types.ModuleType("websockets")
    fake_websockets.exceptions = types.SimpleNamespace(
        ConnectionClosedError=Exception,
        ConnectionClosedOK=Exception,
    )

    core_pkg = types.ModuleType("core")
    core_pkg.__path__ = []
    client_pkg = types.ModuleType("core.client")
    client_pkg.__path__ = []
    audio_pkg = types.ModuleType("core.client.audio")
    audio_pkg.__path__ = [str(ROOT / "core/client/audio")]
    audio_pkg.logger = fake_logger

    modules = {
        "core": core_pkg,
        "core.client": client_pkg,
        "core.client.audio": audio_pkg,
        "core.client.audio.logger": fake_logger,
        "core.client.audio.file_manager": fake_file_manager,
        "core.client.state": fake_state,
        "core.client.connection": fake_connection,
        "core.protocol": fake_protocol,
        "config_client": fake_config,
        "websockets": fake_websockets,
    }
    with patch.dict(sys.modules, modules):
        spec = importlib.util.spec_from_file_location(
            "core.client.audio.recorder", RECORDER_PATH
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
    return module


rec = _load_recorder_module()


def _sine(freq: float, frames: int = 48000, amplitude: float = 0.5) -> np.ndarray:
    t = np.arange(frames, dtype=np.float64) / 48000.0
    return (amplitude * np.sin(2.0 * np.pi * freq * t)).astype(np.float32)


def _decode_audio(message) -> np.ndarray:
    raw = base64.b64decode(message.data)
    return np.frombuffer(raw, dtype=np.float32)


class PCMStreamProcessorTests(unittest.TestCase):
    def test_length_dtype_and_speech_band_amplitude(self):
        processor = rec.PCMStreamProcessor()
        signal = _sine(1000.0, frames=48000, amplitude=0.5)

        output = processor.process(signal)

        self.assertEqual(output.ndim, 1)
        self.assertEqual(output.dtype, np.float32)
        self.assertEqual(len(output), len(signal[::3]))
        self.assertEqual(len(output), 16000)

        steady = output[100:-100]
        expected_rms = 0.5 / np.sqrt(2.0)
        self.assertAlmostEqual(
            float(np.sqrt(np.mean(steady * steady))),
            expected_rms,
            delta=0.01,
        )

        # 非 3 整数倍长度也保持与 input[::3] 一致。
        odd = _sine(700.0, frames=1600)
        odd_output = rec.PCMStreamProcessor().process(odd)
        self.assertEqual(len(odd_output), len(odd[::3]))
        self.assertEqual(len(odd_output), 534)

    def test_high_frequency_alias_is_suppressed(self):
        input_rms = 0.5 / np.sqrt(2.0)
        for freq in (9000.0, 12000.0, 16000.0, 20000.0):
            with self.subTest(freq=freq):
                processor = rec.PCMStreamProcessor()
                tone = _sine(freq, frames=48000, amplitude=0.5)
                output = processor.process(tone)
                steady = output[200:-200]
                output_rms = float(np.sqrt(np.mean(steady * steady)))
                self.assertLess(
                    output_rms,
                    input_rms * 10 ** (-35 / 20),
                    f"{freq:g} Hz 混叠抑制不足",
                )

    def test_chunked_output_matches_whole_signal(self):
        frames = 48013
        t = np.arange(frames, dtype=np.float64) / 48000.0
        signal = (
            0.32 * np.sin(2.0 * np.pi * 440.0 * t)
            + 0.18 * np.sin(2.0 * np.pi * 1700.0 * t)
            + 0.08 * np.sin(2.0 * np.pi * 3300.0 * t)
        ).astype(np.float32)

        whole = rec.PCMStreamProcessor().process(signal)

        chunked_processor = rec.PCMStreamProcessor()
        chunks = []
        cursor = 0
        sizes = (1, 2, 17, 63, 333, 2399, 4801)
        index = 0
        while cursor < frames:
            size = sizes[index % len(sizes)]
            index += 1
            piece = signal[cursor:cursor + size]
            cursor += len(piece)
            chunks.append(chunked_processor.process(piece))
        streamed = np.concatenate(chunks)

        self.assertEqual(len(whole), len(signal[::3]))
        self.assertEqual(len(streamed), len(whole))
        np.testing.assert_allclose(streamed, whole, rtol=0.0, atol=1e-5)

    def test_reset_restores_fresh_stream_state(self):
        processor = rec.PCMStreamProcessor()
        signal = _sine(1000.0, frames=24000)

        processor.process(_sine(3000.0, frames=12345))
        processor.reset()
        after_reset = processor.process(signal)
        fresh = rec.PCMStreamProcessor().process(signal)

        np.testing.assert_allclose(after_reset, fresh, rtol=0.0, atol=1e-6)

    def test_single_missing_channel_keeps_active_channel_amplitude(self):
        frames = 48000
        active_left = _sine(1000.0, frames=frames, amplitude=0.5)
        active_right = _sine(1000.0, frames=frames, amplitude=0.5)
        noise = _sine(500.0, frames=frames, amplitude=0.001)
        cases = {
            "left_only": np.stack(
                [active_left, np.zeros(frames, dtype=np.float32)], axis=1
            ),
            "right_only": np.stack(
                [np.zeros(frames, dtype=np.float32), active_right], axis=1
            ),
            "left_with_faint_right": np.stack([active_left, noise], axis=1),
            "right_with_faint_left": np.stack([noise, active_right], axis=1),
        }
        expected_rms = 0.5 / np.sqrt(2.0)

        for name, stereo in cases.items():
            with self.subTest(case=name):
                output = rec.PCMStreamProcessor().process(stereo)
                self.assertEqual(len(output), frames // 3)
                self.assertEqual(output.dtype, np.float32)
                steady = output[100:-100]
                rms = float(np.sqrt(np.mean(steady * steady)))
                self.assertAlmostEqual(rms, expected_rms, delta=0.01)

    def test_antiphase_channels_do_not_cancel(self):
        tone = _sine(1000.0, frames=48000, amplitude=0.5)
        stereo = np.stack([tone, -tone], axis=1)

        output = rec.PCMStreamProcessor().process(stereo)

        self.assertEqual(len(output), 16000)
        self.assertEqual(output.dtype, np.float32)
        steady = output[100:-100]
        rms = float(np.sqrt(np.mean(steady * steady)))
        self.assertAlmostEqual(rms, 0.5 / np.sqrt(2.0), delta=0.01)

    def test_normal_stereo_mix_does_not_jump_when_levels_trade(self):
        frames = 48000
        t = np.arange(frames, dtype=np.float64) / 48000.0
        carrier = np.sin(2.0 * np.pi * 1000.0 * t)
        envelope = np.sin(2.0 * np.pi * 2.0 * t)
        left = (0.4 + 0.1 * envelope) * carrier
        right = (0.4 - 0.1 * envelope) * carrier
        stereo = np.stack([left, right], axis=1).astype(np.float32)

        processor = rec.PCMStreamProcessor()
        block_rms = []
        for start in range(0, frames, 2400):
            block = processor.process(stereo[start:start + 2400])
            self.assertEqual(len(block), 800)
            if start >= 4800:
                block_rms.append(float(np.sqrt(np.mean(block * block))))

        expected_rms = 0.4 / np.sqrt(2.0)
        self.assertGreater(min(block_rms), expected_rms * 0.97)
        self.assertLess(max(block_rms), expected_rms * 1.03)
        self.assertLess(max(block_rms) / min(block_rms), 1.03)


class _FakeState:
    def __init__(self):
        self.queue_in = asyncio.Queue()
        self.registered_files = {}
        self.popped_files = []

    def register_audio_file(self, task_id, file_path):
        self.registered_files[task_id] = file_path

    def pop_audio_file(self, task_id):
        self.popped_files.append(task_id)
        return self.registered_files.pop(task_id, None)


class _FakeStream:
    def __init__(self, epoch=None):
        self.stream_epoch = epoch


class _FakeApp:
    def __init__(self, epoch=None):
        self.state = _FakeState()
        self.ws = _FakeWebSocketManager()
        if epoch is not None:
            self.stream = _FakeStream(epoch)


class AudioRecorderTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._old_threshold = rec.Config.threshold
        self._old_save_audio = rec.Config.save_audio
        rec.Config.threshold = 0.3
        rec.Config.save_audio = False
        _FakeFileManager.instances.clear()

    def tearDown(self):
        rec.Config.threshold = self._old_threshold
        rec.Config.save_audio = self._old_save_audio

    def _make_recorder(self, epoch=None):
        app = _FakeApp(epoch=epoch)
        recorder = rec.AudioRecorder(app)
        sent = []

        async def capture(message):
            sent.append(message)

        recorder._send_message = capture
        return recorder, app.state, sent

    async def _enqueue(self, state, task_type, time_value, data=None, **extra):
        task = {'type': task_type, 'time': time_value, 'data': data}
        task.update(extra)
        await state.queue_in.put(task)

    async def test_finish_flushes_cache_before_final_message(self):
        recorder, state, sent = self._make_recorder()
        chunk = _sine(1000.0, frames=2400, amplitude=0.5)
        await self._enqueue(state, 'begin', 100.0)
        await self._enqueue(state, 'data', 100.1, chunk)
        await self._enqueue(state, 'finish', 100.2)

        await recorder.record_and_send()

        self.assertEqual(len(sent), 2)
        self.assertFalse(sent[0].is_final)
        self.assertTrue(sent[1].is_final)
        self.assertEqual(sent[1].data, '')
        self.assertEqual(sent[0].time_start, 100.0)
        decoded = _decode_audio(sent[0])
        expected = rec.PCMStreamProcessor().process(chunk)
        self.assertEqual(len(decoded), len(chunk[::3]))
        np.testing.assert_array_equal(decoded, expected)

    async def test_stale_frames_do_not_leak_between_sessions(self):
        recorder, state, sent = self._make_recorder()
        chunk_one = _sine(1000.0, frames=2400, amplitude=0.5)
        chunk_two = _sine(1500.0, frames=1200, amplitude=0.4)
        stale = _sine(400.0, frames=4800, amplitude=0.5)

        # 第一次会话正常结束；结束后残留的帧和下一次会话的数据都预先入队。
        await self._enqueue(state, 'begin', 100.0)
        await self._enqueue(state, 'data', 100.1, chunk_one)
        await self._enqueue(state, 'finish', 100.2)
        await self._enqueue(state, 'data', 100.3, stale)
        await self._enqueue(state, 'begin', 200.0)
        await self._enqueue(state, 'data', 200.1, chunk_two)
        await self._enqueue(state, 'finish', 200.2)

        await recorder.record_and_send()
        first_non_final = [m for m in sent if not m.is_final]
        self.assertEqual(len(first_non_final), 1)
        self.assertEqual(len(_decode_audio(first_non_final[0])), len(chunk_one[::3]))

        sent.clear()
        await recorder.record_and_send()
        second_non_final = [m for m in sent if not m.is_final]
        self.assertEqual(len(second_non_final), 1)
        self.assertEqual(second_non_final[0].time_start, 200.0)
        decoded = _decode_audio(second_non_final[0])
        expected = rec.PCMStreamProcessor().process(chunk_two)
        self.assertEqual(len(decoded), len(chunk_two[::3]))
        np.testing.assert_array_equal(decoded, expected)

    async def test_old_stream_epoch_frames_are_dropped(self):
        recorder, state, sent = self._make_recorder(epoch=2)
        old_epoch = _sine(700.0, frames=2400, amplitude=0.5)
        current_epoch = _sine(1000.0, frames=2400, amplitude=0.5)

        await self._enqueue(state, 'begin', 100.0)
        await self._enqueue(state, 'data', 100.1, old_epoch, _epoch=1)
        await self._enqueue(state, 'data', 100.1, current_epoch, _epoch=2)
        await self._enqueue(state, 'finish', 100.2)

        await recorder.record_and_send()

        non_final = [m for m in sent if not m.is_final]
        self.assertEqual(len(non_final), 1)
        decoded = _decode_audio(non_final[0])
        expected = rec.PCMStreamProcessor().process(current_epoch)
        np.testing.assert_array_equal(decoded, expected)

    async def test_cached_chunks_and_stream_chunks_remain_continuous(self):
        recorder, state, sent = self._make_recorder()
        chunks = [
            _sine(600.0, frames=1200, amplitude=0.3),
            _sine(900.0, frames=2400, amplitude=0.3),
            _sine(1200.0, frames=1617, amplitude=0.2),
        ]

        await self._enqueue(state, 'begin', 100.0)
        await self._enqueue(state, 'data', 100.1, chunks[0])   # 阈值内缓存
        await self._enqueue(state, 'data', 100.4, chunks[1])   # 合并缓存并发送
        await self._enqueue(state, 'data', 100.5, chunks[2])
        await self._enqueue(state, 'finish', 100.6)

        await recorder.record_and_send()

        non_final = [m for m in sent if not m.is_final]
        self.assertEqual(len(non_final), 2)
        streamed = np.concatenate([_decode_audio(m) for m in non_final])

        expected_processor = rec.PCMStreamProcessor()
        expected = np.concatenate([expected_processor.process(c) for c in chunks])
        total_frames = sum(len(c) for c in chunks)
        self.assertEqual(len(streamed), (total_frames + 2) // 3)
        np.testing.assert_allclose(streamed, expected, rtol=0.0, atol=1e-5)

    async def test_short_cached_session_creates_and_finishes_audio_file(self):
        rec.Config.save_audio = True
        recorder, state, sent = self._make_recorder()
        chunk = np.stack([_sine(1000.0, frames=1200), _sine(1000.0, frames=1200)], axis=1)

        await self._enqueue(state, 'begin', 100.0)
        await self._enqueue(state, 'data', 100.1, chunk)
        await self._enqueue(state, 'finish', 100.2)

        await recorder.record_and_send()

        self.assertEqual(len(_FakeFileManager.instances), 1)
        manager = _FakeFileManager.instances[0]
        self.assertEqual(manager.created, (2, 100.0))
        self.assertFalse(manager.write_before_create)
        self.assertEqual(len(manager.writes), 1)
        np.testing.assert_array_equal(manager.writes[0], chunk)
        self.assertEqual(manager.finish_count, 1)
        self.assertIn(recorder.task_id, state.registered_files)

        non_final = [m for m in sent if not m.is_final]
        self.assertEqual(len(non_final), 1)
        self.assertEqual(len(_decode_audio(non_final[0])), len(chunk[::3]))

    async def test_cancel_clears_cache_and_session_state(self):
        recorder, state, sent = self._make_recorder()
        await self._enqueue(state, 'begin', 100.0)
        await self._enqueue(state, 'data', 100.1, _sine(1000.0, frames=1200))

        task = asyncio.create_task(recorder.record_and_send())
        for _ in range(100):
            if recorder._cache:
                break
            await asyncio.sleep(0)
        self.assertEqual(len(recorder._cache), 1)

        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        self.assertEqual(recorder._cache, [])
        self.assertFalse(recorder._session_active)
        self.assertEqual(sent, [])


if __name__ == "__main__":
    unittest.main()
