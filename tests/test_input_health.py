# coding: utf-8
"""输入健康检查全流程回归测试。

覆盖：真实 16 kHz 发送 PCM 的 peak/RMS、严格静音双阈值、有界内存、
静音识别出 Oh 时全链路拦截、正常小声短词 Oh 保留、空白/标点清理，
以及静音/空白结果仍保留录音归档清理与重连观察。
"""

from __future__ import annotations

import asyncio
import base64
import math
import unittest
from contextlib import ExitStack, contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from config_client import ClientConfig as Config
from core.client.audio import recorder as recorder_module
from core.client.audio.input_health import (
    InputHealth,
    InputHealthAccumulator,
    MAX_PENDING_TASKS,
    SILENT_PEAK_THRESHOLD,
    SILENT_RMS_THRESHOLD,
    clear_input_health,
    is_silent_values,
    peek_input_health,
    pending_input_health_count,
    pop_input_health,
    record_input_health,
)
from core.client.audio import stream as stream_module
from core.client.audio.stream import AudioStreamManager
from core.client.output import result_processor as rp
from core.protocol import RecognitionMessage


class NullConsole:
    def print(self, *args, **kwargs):
        return None

    def line(self):
        return None


class RecordingLogger:
    def __init__(self):
        self.debugs = []
        self.infos = []
        self.warnings = []
        self.errors = []

    @staticmethod
    def _text(args):
        return " ".join(str(arg) for arg in args)

    def debug(self, *args, **kwargs):
        self.debugs.append(self._text(args))

    def info(self, *args, **kwargs):
        self.infos.append(self._text(args))

    def warning(self, *args, **kwargs):
        self.warnings.append(self._text(args))

    def error(self, *args, **kwargs):
        self.errors.append(self._text(args))


class StubPhonemeCorrector:
    def __init__(self, calls):
        self.calls = calls

    def correct(self, text, k=10):
        self.calls.append(("phoneme", text))
        return SimpleNamespace(text=text, matches=[], similars=[])


class StubRuleCorrector:
    def __init__(self, calls, transform=None):
        self.calls = calls
        self.transform = transform

    def substitute(self, text):
        self.calls.append(("rule", text))
        return self.transform(text) if self.transform else text


class SpyHotword:
    def __init__(self, rule_transform=None):
        self.context_correct = []
        self.observed = []
        self.calls = []
        self.phoneme = StubPhonemeCorrector(self.calls)
        self.rule = StubRuleCorrector(self.calls, rule_transform)

    def correct_with_context(self, text):
        self.context_correct.append(text)
        return text

    def observe_context(self, text):
        self.observed.append(text)

    def get_phoneme_corrector(self):
        return self.phoneme

    def get_rule_corrector(self):
        return self.rule


class FakeOutput:
    def __init__(self):
        self.outputs = []

    async def output(self, text, paste=None):
        self.outputs.append(text)


class FakeLLM:
    def __init__(self):
        self.calls = []

    async def process_and_output(self, text, paste=None, matched_hotwords=None):
        self.calls.append(
            {"text": text, "paste": paste, "matched_hotwords": matched_hotwords}
        )
        return SimpleNamespace(
            result=text,
            processed=False,
            token_count=0,
            polish_time=0.0,
            generation_time=0.0,
            input_text=text,
            role_name="",
        )


class FakeDiary:
    def __init__(self):
        self.writes = []

    def write(self, text, time_start, file_audio=None):
        self.writes.append((text, time_start, file_audio))


class FakeStream:
    def __init__(self, epoch=1):
        self.stream_epoch = epoch
        self.final_results = []

    def observe_recognition_result(self, text):
        self.final_results.append(text)


class FakeState:
    def __init__(self):
        self.queue_in = asyncio.Queue()
        self.recording = False
        self.websocket = None
        self.last_recognition_text = None
        self.last_output_text = None
        self.audio_files = {}
        self.popped_files = []

    def register_audio_file(self, task_id, file_path):
        self.audio_files[task_id] = file_path

    def pop_audio_file(self, task_id):
        self.popped_files.append(task_id)
        return self.audio_files.pop(task_id, None)

    def set_output_text(self, text):
        self.last_output_text = text


class FakeApp:
    def __init__(self, hotword=None, output=None, llm=None):
        self.state = FakeState()
        self.stream = FakeStream()
        self.ws = SimpleNamespace(is_connected=False)
        self.hotword = hotword or SpyHotword()
        self.output = output or FakeOutput()
        self.llm = llm or FakeLLM()
        self.diary = FakeDiary()


@contextmanager
def patched_config(**overrides):
    values = {
        "hot": True,
        "traditional_convert": False,
        "llm_enabled": False,
        "save_audio": False,
        "paste": True,
        "paste_apps": [],
        "enter_apps": [],
        "trash_punc": "，。,.",
        "trash_punc_apps": [],
        "threshold": 0.3,
    }
    values.update(overrides)
    with ExitStack() as stack:
        for name, value in values.items():
            stack.enter_context(patch.object(Config, name, value))
        yield


def _quiet_sine(amplitude=0.001, frames=48000, freq=1000.0):
    t = np.arange(frames, dtype=np.float64) / 48000.0
    return (amplitude * np.sin(2.0 * np.pi * freq * t)).astype(np.float32)


def _decode_audio(message):
    return np.frombuffer(base64.b64decode(message.data), dtype=np.float32)


class InputHealthUnitTests(unittest.TestCase):
    def setUp(self):
        clear_input_health()

    def tearDown(self):
        clear_input_health()

    def test_silent_threshold_requires_both_strict_limits(self):
        self.assertTrue(is_silent_values(0.0, 0.0))
        self.assertTrue(is_silent_values(0.000319, 0.000059))

        # 两个阈值都是严格小于；任一达到阈值都不能判静音。
        self.assertFalse(is_silent_values(SILENT_PEAK_THRESHOLD, 0.0))
        self.assertFalse(is_silent_values(0.0, SILENT_RMS_THRESHOLD))
        self.assertFalse(is_silent_values(0.00030, 0.00030))

    def test_accumulator_matches_whole_pcm_without_retaining_audio(self):
        chunks = [
            _quiet_sine(0.001, frames=12000, freq=800.0),
            _quiet_sine(0.002, frames=18000, freq=1500.0),
            np.zeros(6000, dtype=np.float32),
        ]
        whole = np.concatenate(chunks)
        expected_peak = float(np.max(np.abs(whole)))
        expected_rms = math.sqrt(float(np.mean(np.square(whole, dtype=np.float64))))

        accumulator = InputHealthAccumulator()
        for chunk in chunks:
            accumulator.add(chunk)
        snapshot = accumulator.snapshot()

        self.assertAlmostEqual(snapshot.peak, expected_peak, places=7)
        self.assertAlmostEqual(snapshot.rms, expected_rms, places=7)
        self.assertEqual(snapshot.sample_count, len(whole))
        self.assertFalse(snapshot.is_silent)
        # 只保留标量，不把任何音频数组挂在对象上。
        for value in vars(accumulator).values():
            self.assertNotIsInstance(value, np.ndarray)
        self.assertNotIsInstance(snapshot.peak, np.ndarray)
        self.assertNotIsInstance(snapshot.rms, np.ndarray)

        accumulator.reset()
        self.assertTrue(accumulator.snapshot().is_silent)
        self.assertEqual(accumulator.snapshot().sample_count, 0)

    def test_pending_registry_is_bounded_and_pops_by_task_id(self):
        for index in range(MAX_PENDING_TASKS + 3):
            record_input_health(f"task-{index}", InputHealth(0.0, 0.0, 0))
        self.assertEqual(pending_input_health_count(), MAX_PENDING_TASKS)
        self.assertIsNone(peek_input_health("task-0"))
        self.assertIsNotNone(peek_input_health(f"task-{MAX_PENDING_TASKS + 2}"))

        latest = f"task-{MAX_PENDING_TASKS + 2}"
        popped = pop_input_health(latest)
        self.assertIsNotNone(popped)
        self.assertTrue(popped.is_silent)
        self.assertIsNone(pop_input_health(latest))
        self.assertEqual(pending_input_health_count(), MAX_PENDING_TASKS - 1)

    def test_record_accepts_accumulator_snapshot(self):
        accumulator = InputHealthAccumulator()
        accumulator.add(_quiet_sine(0.001, frames=24000))
        recorded = record_input_health("acc-task", accumulator)
        self.assertAlmostEqual(recorded.peak, accumulator.peak, places=7)
        self.assertEqual(pop_input_health("acc-task"), recorded)


class InputHealthFlowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        clear_input_health()
        self.recorded_outputs = []
        self._rp_patches = [
            patch.object(rp, "logger", RecordingLogger()),
            patch.object(stream_module, "logger", RecordingLogger()),
            patch.object(rp, "console", NullConsole()),
            patch.object(
                rp,
                "get_active_window_info",
                lambda: {"process_name": "notepad.exe"},
            ),
            patch.object(rp, "broadcast_output_udp", lambda text: None),
            patch.object(rp, "write_llm_md", lambda *args, **kwargs: None),
            patch.object(
                rp,
                "record_output",
                lambda task_id, text: self.recorded_outputs.append((task_id, text)),
            ),
        ]
        for patcher in self._rp_patches:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self._rp_patches):
            patcher.stop()
        clear_input_health()

    async def _run_recording(self, app, chunk, recorder_logger=None):
        async def capture(message):
            sent.append(message)

        sent = []
        recorder = recorder_module.AudioRecorder(app)
        recorder._send_message = capture
        await app.state.queue_in.put({"type": "begin", "time": 100.0, "data": None})
        await app.state.queue_in.put({"type": "data", "time": 100.1, "data": chunk})
        await app.state.queue_in.put({"type": "finish", "time": 100.4, "data": None})

        patches = [
            patch.object(recorder_module, "console", NullConsole()),
            patch.object(
                recorder_module,
                "logger",
                recorder_logger or RecordingLogger(),
            ),
        ]
        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            await recorder.record_and_send()
        return recorder, sent

    def _final_message(self, sent_final, text):
        return RecognitionMessage(
            task_id=sent_final.task_id,
            is_final=True,
            duration=1.0,
            time_start=sent_final.time_start,
            time_submit=100.4,
            time_complete=100.5,
            text=text,
        )

    async def test_full_flow_silent_oh_is_ignored_but_cleanup_and_reconnect_remain(self):
        app = FakeApp()
        app.state.last_recognition_text = "上一次识别"
        app.state.last_output_text = "上一次输出"
        rec_logger = RecordingLogger()
        silent_chunk = np.zeros((48000, 1), dtype=np.float32)

        with patched_config(hot=True, llm_enabled=True, save_audio=False):
            recorder, sent = await self._run_recording(app, silent_chunk, rec_logger)
            self.assertEqual(len(sent), 2)
            self.assertFalse(sent[0].is_final)
            self.assertTrue(sent[1].is_final)
            task_id = sent[1].task_id

            # 统计基于真实发出的 16 kHz PCM，且静音日志使用固定标记。
            decoded = _decode_audio(sent[0])
            self.assertEqual(decoded.dtype, np.float32)
            health = peek_input_health(task_id)
            self.assertIsNotNone(health)
            self.assertTrue(health.is_silent)
            self.assertAlmostEqual(health.peak, float(np.max(np.abs(decoded))), places=7)
            self.assertAlmostEqual(health.rms, 0.0, places=7)
            warning_text = " ".join(rec_logger.warnings)
            info_text = " ".join(rec_logger.infos)
            self.assertIn("CW_INPUT_SILENT", warning_text)
            self.assertIn("peak=0.000000", warning_text)
            self.assertIn("rms=0.000000", warning_text)
            self.assertNotIn("CW_INPUT_SIGNAL", info_text)

            processor = rp.ResultProcessor(app)
            # 服务端即使幻觉出短词 Oh，也必须按空处理。
            await processor._handle_message(self._final_message(sent[1], "Oh"))

        self.assertEqual(app.output.outputs, [])
        self.assertEqual(app.llm.calls, [])
        self.assertEqual(self.recorded_outputs, [])
        self.assertEqual(app.hotword.context_correct, [])
        self.assertEqual(app.hotword.observed, [])
        self.assertEqual(app.hotword.calls, [])
        self.assertEqual(app.state.last_recognition_text, "上一次识别")
        self.assertEqual(app.state.last_output_text, "上一次输出")
        self.assertIn(task_id, app.state.popped_files)
        self.assertEqual(app.stream.final_results, [""])
        self.assertIsNone(pop_input_health(task_id))

    async def test_full_flow_normal_quiet_short_word_oh_is_kept(self):
        app = FakeApp(hotword=SpyHotword())
        app.state.last_recognition_text = "上一次识别"
        app.state.last_output_text = "上一次输出"
        rec_logger = RecordingLogger()
        quiet_chunk = _quiet_sine(amplitude=0.001, frames=48000)
        self.assertGreater(float(np.mean(quiet_chunk * quiet_chunk)) ** 0.5, SILENT_RMS_THRESHOLD)

        with patched_config(hot=True, llm_enabled=False, save_audio=False):
            _recorder, sent = await self._run_recording(app, quiet_chunk, rec_logger)
            task_id = sent[1].task_id
            decoded = _decode_audio(sent[0])
            health = peek_input_health(task_id)
            self.assertIsNotNone(health)
            self.assertFalse(health.is_silent)
            self.assertGreater(health.peak, SILENT_PEAK_THRESHOLD)
            self.assertGreater(health.rms, SILENT_RMS_THRESHOLD)
            self.assertAlmostEqual(health.peak, float(np.max(np.abs(decoded))), places=7)
            self.assertAlmostEqual(
                health.rms,
                math.sqrt(float(np.mean(np.square(decoded, dtype=np.float64)))),
                places=7,
            )

            warning_text = " ".join(rec_logger.warnings)
            info_text = " ".join(rec_logger.infos)
            self.assertNotIn("CW_INPUT_SILENT", warning_text)
            self.assertIn("CW_INPUT_SIGNAL", info_text)
            self.assertIn("peak=", info_text)
            self.assertIn("rms=", info_text)

            processor = rp.ResultProcessor(app)
            await processor._handle_message(self._final_message(sent[1], "Oh"))

        self.assertEqual(app.output.outputs, ["Oh"])
        self.assertEqual(app.llm.calls, [])
        self.assertEqual(self.recorded_outputs, [(task_id, "Oh")])
        self.assertEqual(app.state.last_recognition_text, "Oh")
        self.assertEqual(app.state.last_output_text, "Oh")
        self.assertEqual(app.hotword.observed, ["Oh"])
        self.assertEqual(app.stream.final_results, ["Oh"])
        self.assertIn(task_id, app.state.popped_files)

    async def test_non_silent_blank_and_punctuation_only_never_clear_output_and_archive_cleans(self):
        app = FakeApp()
        app.state.last_recognition_text = "上一次识别"
        app.state.last_output_text = "上一次输出"
        archive_renames = []

        class FakeAudioFileManager:
            def __init__(self):
                self.file_path = None

            def rename(self, text, time_start):
                archive_renames.append((self.file_path, text, time_start))
                return Path("archived-audio.wav")

        cases = ["", "   ", " 。", "  ，"]
        with patched_config(hot=True, llm_enabled=True, save_audio=True):
            with patch.object(rp, "AudioFileManager", FakeAudioFileManager):
                processor = rp.ResultProcessor(app)
                for index, recognized in enumerate(cases):
                    task_id = f"blank-{index}"
                    # 明确非静音的 PCM 健康记录，走非静音空白分支。
                    record_input_health(
                        task_id,
                        InputHealth(peak=0.01, rms=0.005, sample_count=48000),
                    )
                    if index == 2:
                        app.state.audio_files[task_id] = Path("temp-audio.wav")
                    await processor._handle_message(
                        RecognitionMessage(
                            task_id=task_id,
                            is_final=True,
                            duration=1.0,
                            time_start=100.0,
                            time_submit=100.4,
                            time_complete=100.5,
                            text=recognized,
                        )
                    )

        self.assertEqual(app.output.outputs, [])
        self.assertEqual(app.llm.calls, [])
        self.assertEqual(self.recorded_outputs, [])
        self.assertEqual(app.state.last_recognition_text, "上一次识别")
        self.assertEqual(app.state.last_output_text, "上一次输出")
        self.assertEqual(app.stream.final_results, ["", "", "", ""])
        self.assertEqual(
            app.state.popped_files,
            ["blank-0", "blank-1", "blank-2", "blank-3"],
        )
        self.assertEqual(
            archive_renames,
            [(Path("temp-audio.wav"), "", 100.0)],
        )
        # 录音归档/日记仍保留，但写入的是空文本而不是幻觉文本。
        self.assertEqual(len(app.diary.writes), len(cases))
        self.assertTrue(all(item[0] == "" for item in app.diary.writes))

    async def test_silent_and_blank_finals_drive_observe_recognition_result_reconnect(self):
        app = FakeApp()
        manager = AudioStreamManager(app)
        app.stream = manager
        processor = rp.ResultProcessor(app)

        with patched_config(hot=True, llm_enabled=False, save_audio=False):
            for index in range(manager.EMPTY_RESULT_REOPEN_THRESHOLD):
                task_id = f"reconnect-{index}"
                if index % 2 == 0:
                    record_input_health(task_id, InputHealth(0.0, 0.0, 0))
                    recognized = "Oh"
                else:
                    record_input_health(
                        task_id,
                        InputHealth(peak=0.01, rms=0.005, sample_count=48000),
                    )
                    recognized = " 。"
                await processor._handle_message(
                    RecognitionMessage(
                        task_id=task_id,
                        is_final=True,
                        duration=1.0,
                        time_start=100.0,
                        time_submit=100.4,
                        time_complete=100.5,
                        text=recognized,
                    )
                )

        self.assertEqual(manager._consecutive_empty_results, 0)
        self.assertIsNotNone(manager._pending_reopen_reason)
        self.assertIn("连续 3 次最终识别为空", manager._pending_reopen_reason)
        self.assertTrue(manager._monitor_wake.is_set())


if __name__ == "__main__":
    unittest.main()
