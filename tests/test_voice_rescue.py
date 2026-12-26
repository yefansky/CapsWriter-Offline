# coding: utf-8
"""声学确认救援与输入健康特征传递测试（全部使用模拟数据，不读写真实音频）。"""

from __future__ import annotations

import asyncio
import unittest
from contextlib import ExitStack, contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np

from config_client import ClientConfig as Config
from core.client.audio import input_health
from core.client.audio import voice_match
from core.client.audio.input_health import (
    InputHealth,
    InputHealthAccumulator,
    MAX_FEATURE_FRAMES,
    MAX_FEATURE_SAMPLES,
    clear_input_health,
    pending_feature_bytes,
    pending_input_health_count,
    peek_input_health,
    pop_input_health,
    record_input_health,
)
from core.client.hotword import voice_rescue
from core.client.output import result_processor as rp
from core.protocol import RecognitionMessage


def _features():
    return np.zeros((40, 4), dtype=np.float32)


def _templates(*keys):
    return {key: np.ones((6, 4), dtype=np.float32) for key in keys}


def _run_rescue(text, terms, templates, score_map, features=None):
    calls = []

    def fake_match(features_array, template, center, radius):
        calls.append({"template": template, "center": center, "radius": radius})
        if isinstance(score_map, (list, tuple)):
            for marker, value in score_map:
                if template is marker:
                    return value
            return 0.0
        if isinstance(score_map, dict):
            return next(iter(score_map.values())) if score_map else 0.0
        return float(score_map)

    with patch.object(voice_rescue, "_match_score", side_effect=fake_match):
        result = voice_rescue.rescue(
            text, terms, features if features is not None else _features(), templates
        )
    return result, calls


class VoiceRescueCandidateTests(unittest.TestCase):
    def test_sub_agent_candidates_and_trailing_head_consumption(self):
        templates = _templates("子agent")
        cases = {
            "Z 一群头去干个活": "子agent去干个活",
            "Z一群去做事": "子agent去做事",
            "字眼群": "子agent",
            "职业群": "子agent",
            "职业头": "子agent",
            "自拍镜头": "子agent",
            "子一群": "子agent",
            "子眼群": "子agent",
        }
        for source, expected in cases.items():
            result, _ = _run_rescue(source, ["子agent"], templates, 0.9)
            self.assertEqual(result, expected, source)

    def test_head_is_only_consumed_before_go_do(self):
        result, _ = _run_rescue(
            "Z 一群头很厉害", ["子agent"], _templates("子agent"), 0.9
        )
        self.assertEqual(result, "子agent头很厉害")

    def test_main_agent_candidates(self):
        templates = _templates("主agent")
        cases = {
            "做安全头去干个活": "主agent去干个活",
            "做眼群头去做事": "主agent去做事",
            "主镜头": "主agent",
        }
        for source, expected in cases.items():
            result, _ = _run_rescue(source, ["主agent"], templates, 0.9)
            self.assertEqual(result, expected, source)

    def test_design_requires_context(self):
        templates = _templates("design")
        positives = {
            "叠字案是一个留痕文件": "design是一个留痕文件",
            "你帮我点赞，里面看看": "你帮我design，里面看看",
            "DZAN文档": "design文档",
        }
        for source, expected in positives.items():
            result, _ = _run_rescue(source, ["design"], templates, 0.9)
            self.assertEqual(result, expected, source)
        for source in ("这个提案不错", "帮我点赞", "dictan 是一个普通词", "点个赞不错"):
            result, calls = _run_rescue(source, ["design"], templates, 0.9)
            self.assertEqual(result, source)
            self.assertEqual(calls, [])

    def test_design_like_only_in_design_context(self):
        templates = _templates("design")
        positives = {
            "在留痕里面点赞": "在留痕里面design",
            "这个点赞在文档里": "这个design在文档里",
            "留痕点赞": "留痕design",
        }
        for source, expected in positives.items():
            result, _ = _run_rescue(source, ["design"], templates, 0.9)
            self.assertEqual(result, expected, source)
        for source in ("帮我点赞", "这个点赞不错", "点赞这个功能", "我点赞了"):
            result, calls = _run_rescue(source, ["design"], templates, 0.9)
            self.assertEqual(result, source, source)
            self.assertEqual(calls, [], source)

    def test_svn_candidates_context_and_safety(self):
        templates = _templates("SVN")
        cases = {
            "SBN提交记录": "SVN 提交记录",
            "S文提交": "SVN 提交",
            "SBN的记录": "SVN 的记录",
            "SBN": "SVN",
            "S文": "SVN",
        }
        for source, expected in cases.items():
            result, _ = _run_rescue(source, ["SVN"], templates, 0.9)
            self.assertEqual(result, expected, source)
        for source in ("SBN公司", "提交SBN公司", "S文档", "/tmp/SBN提交"):
            result, calls = _run_rescue(source, ["SVN"], templates, 0.9)
            self.assertEqual(result, source)
            self.assertEqual(calls, [])

    def test_svn_company_terms_rejected_even_with_high_score(self):
        templates = _templates("SVN")
        for source in (
            "SBN公司",
            "SBN 公司",
            "SBN集团",
            "SBN 企业",
            "提交SBN 品牌",
            "SBN的组织",
        ):
            result, _ = _run_rescue(source, ["SVN"], templates, 0.99)
            self.assertEqual(result, source, source)

    def test_svn_second_occurrence_after_space_without_comma(self):
        templates = _templates("SVN")
        result, _ = _run_rescue(
            "SBN 提交记录里面的 SBN 它", ["SVN"], templates, 0.9
        )
        self.assertEqual(result, "SVN 提交记录里面的 SVN 它")

    def test_protected_words_paths_identifiers_and_ordinary_text(self):
        templates = _templates("子agent", "主agent", "design", "SVN")
        terms = list(templates)
        for source in (
            "子代理和主代理",
            "/tmp/子眼群",
            "C:/x/主镜头",
            "DZAN_x 文档",
            "子眼群_extra",
            "这个提案不错",
        ):
            result, _ = _run_rescue(source, terms, templates, 0.99)
            self.assertEqual(result, source)


class VoiceRescueEvidenceTests(unittest.TestCase):
    def test_requires_registered_term_and_template(self):
        result, calls = _run_rescue(
            "子眼群", ["子agent"], _templates("design"), 0.99
        )
        self.assertEqual(result, "子眼群")
        self.assertEqual(calls, [])

        result, calls = _run_rescue("子眼群", ["design"], _templates("子agent"), 0.99)
        self.assertEqual(result, "子眼群")
        self.assertEqual(calls, [])
        result, calls = _run_rescue("子眼群", [], _templates("子agent"), 0.99)
        self.assertEqual(result, "子眼群")

    def test_threshold_default_and_per_word_override(self):
        templates = _templates("子agent")
        result, _ = _run_rescue("子眼群", ["子agent"], templates, 0.79)
        self.assertEqual(result, "子眼群")
        result, _ = _run_rescue("子眼群", ["子agent"], templates, 0.80)
        self.assertEqual(result, "子agent")

        with patch.dict(voice_rescue.WORD_THRESHOLDS, {}, clear=True):
            with patch.object(voice_rescue, "DEFAULT_THRESHOLD", 0.90):
                result, _ = _run_rescue("子眼群", ["子agent"], templates, 0.85)
                self.assertEqual(result, "子眼群")

        svn = _templates("SVN")
        with patch.dict(voice_rescue.WORD_THRESHOLDS, {"SVN": 0.95}, clear=False):
            result, _ = _run_rescue("SBN提交", ["SVN"], svn, 0.90)
            self.assertEqual(result, "SBN提交")
            result, _ = _run_rescue("SBN提交", ["SVN"], svn, 0.95)
            self.assertEqual(result, "SVN 提交")

    def test_calibrated_thresholds_per_target(self):
        cases = [
            ("子agent", "子眼群", "子agent", 0.80, 0.799),
            ("主agent", "主镜头", "主agent", 0.72, 0.719),
            ("design", "DZAN文档", "design文档", 0.66, 0.659),
            ("SVN", "SBN", "SVN", 0.74, 0.739),
        ]
        for target, text, expected, passing, failing in cases:
            templates = _templates(target)
            result, _ = _run_rescue(text, [target], templates, failing)
            self.assertEqual(result, text, (target, failing))
            result, _ = _run_rescue(text, [target], templates, passing)
            self.assertEqual(result, expected, (target, passing))

    def test_multiple_templates_and_max_score(self):
        tpl1 = np.ones((6, 4), dtype=np.float32)
        tpl2 = np.full((6, 4), 2.0, dtype=np.float32)
        templates = {"子agent": tpl1, "子agent#2": tpl2, "其他": tpl1}
        result, calls = _run_rescue(
            "子眼群",
            ["子agent"],
            templates,
            [(tpl1, 0.4), (tpl2, 0.91)],
        )
        self.assertEqual(result, "子agent")
        self.assertEqual(len(calls), 2)

    def test_multiple_templates_break_on_first_passing_score(self):
        tpl1 = np.ones((6, 4), dtype=np.float32)
        tpl2 = np.full((6, 4), 2.0, dtype=np.float32)
        tpl3 = np.full((6, 4), 3.0, dtype=np.float32)
        templates = {"子agent": tpl1, "子agent#2": tpl2, "子agent#3": tpl3}
        result, calls = _run_rescue(
            "子眼群",
            ["子agent"],
            templates,
            [(tpl1, 0.81), (tpl2, 0.2), (tpl3, 0.2)],
        )
        self.assertEqual(result, "子agent")
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0]["template"], tpl1)

    def test_empty_or_invalid_features_and_module_errors_degrade(self):
        templates = _templates("子agent")
        result = voice_rescue.rescue("子眼群", ["子agent"], None, templates)
        self.assertEqual(result, "子眼群")
        result = voice_rescue.rescue(
            "子眼群", ["子agent"], np.zeros((0, 4), np.float32), templates
        )
        self.assertEqual(result, "子眼群")
        with patch.object(voice_rescue, "_match_score", side_effect=RuntimeError("x")):
            result = voice_rescue.rescue(
                "子眼群", ["子agent"], _features(), templates
            )
        self.assertEqual(result, "子眼群")
        with patch.object(voice_rescue, "_match_score", side_effect=RuntimeError("x")):
            result = voice_rescue.rescue(
                None, ["子agent"], _features(), templates
            )
        self.assertIsNone(result)

    def test_center_radius_and_short_sentence_relaxation(self):
        templates = _templates("子agent")
        long_text = "今天请帮我把这个子眼群任务认真处理一下"
        _, calls = _run_rescue(long_text, ["子agent"], templates, 0.9)
        self.assertTrue(calls)
        self.assertAlmostEqual(calls[0]["radius"], 0.22, places=6)
        self.assertGreaterEqual(calls[0]["center"], 0.0)
        self.assertLessEqual(calls[0]["center"], 1.0)

        _, short_calls = _run_rescue("子眼群", ["子agent"], templates, 0.9)
        self.assertTrue(short_calls)
        self.assertGreater(short_calls[0]["radius"], 0.22)

    def test_cost_is_bounded_per_target(self):
        templates = _templates("子agent")
        text = "字眼群，字眼群，字眼群，字眼群"
        result, calls = _run_rescue(text, ["子agent"], templates, 0.1)
        self.assertEqual(result, text)
        self.assertEqual(
            len(calls), min(4, voice_rescue.MAX_CANDIDATES_PER_TARGET)
        )


class VoiceRescueTemplateCacheTests(unittest.TestCase):
    def tearDown(self):
        voice_rescue.reset_template_cache()

    def test_cache_refreshes_when_signature_changes(self):
        class FakeModule:
            def __init__(self):
                self.calls = 0

            def load_templates(self):
                self.calls += 1
                return {"子agent": np.ones((2, 4), np.float32) * self.calls}

        module = FakeModule()
        signatures = iter(["sig-1", "sig-1", "sig-2"])
        voice_rescue.reset_template_cache()
        with patch.object(voice_rescue, "_voice_match_module", return_value=module):
            with patch.object(
                voice_rescue, "_template_source_path", return_value=None
            ):
                with patch.object(
                    voice_rescue,
                    "_template_signature_for",
                    side_effect=lambda _path: next(signatures),
                ):
                    first = voice_rescue.load_templates_cached()
                    second = voice_rescue.load_templates_cached()
                    third = voice_rescue.load_templates_cached()
        self.assertEqual(module.calls, 2)
        self.assertIs(first, second)
        self.assertIsNot(second, third)
        self.assertEqual(float(third["子agent"][0, 0]), 2.0)

    def test_load_failure_returns_empty(self):
        class BrokenModule:
            def load_templates(self):
                raise RuntimeError("bad file")

        voice_rescue.reset_template_cache()
        with patch.object(
            voice_rescue, "_voice_match_module", return_value=BrokenModule()
        ):
            with patch.object(
                voice_rescue, "_template_source_path", return_value=None
            ):
                self.assertEqual(voice_rescue.load_templates_cached(), {})


class InputHealthFeatureTests(unittest.TestCase):
    def setUp(self):
        clear_input_health()

    def tearDown(self):
        clear_input_health()

    def _pcm(self, frames):
        return np.linspace(-0.1, 0.1, frames, dtype=np.float32)

    def test_no_templates_keeps_original_flow_without_extracting(self):
        accumulator = InputHealthAccumulator()
        with patch.object(voice_match, "load_templates", return_value={}):
            with patch.object(voice_match, "features") as extract:
                accumulator.add(self._pcm(1600))
                snapshot = accumulator.snapshot()
        extract.assert_not_called()
        self.assertIsNone(snapshot.features)
        self.assertEqual(snapshot.sample_count, 1600)

    def test_template_extraction_is_chunked_and_snapshot_carries_features(self):
        templates = {"子agent": np.ones((6, 4), np.float32)}
        accumulator = InputHealthAccumulator()

        def fake_features(pcm):
            return np.ones((max(1, len(pcm) // 160), 4), np.float32)

        with patch.object(voice_match, "load_templates", return_value=templates):
            with patch.object(
                voice_match, "features", side_effect=fake_features
            ) as extract:
                accumulator.add(self._pcm(1600))
                accumulator.add(self._pcm(3200))
                snapshot = accumulator.snapshot()
        self.assertEqual(extract.call_count, 2)
        self.assertIsInstance(snapshot.features, np.ndarray)
        self.assertEqual(snapshot.features.shape, (30, 4))
        self.assertFalse(snapshot.features.flags.writeable)
        self.assertEqual(snapshot.sample_count, 4800)

        recorded = record_input_health("task-voice", snapshot)
        self.assertIs(pop_input_health("task-voice").features, snapshot.features)
        self.assertIs(recorded.features, snapshot.features)
        accumulator.reset()
        self.assertIsNone(accumulator.snapshot().features)

    def test_longer_than_60_seconds_skips_whole_recording(self):
        templates = {"子agent": np.ones((6, 4), np.float32)}
        accumulator = InputHealthAccumulator()
        chunk = self._pcm(16000)

        def fake_features(pcm):
            return np.ones((100, 4), np.float32)

        with patch.object(voice_match, "load_templates", return_value=templates):
            with patch.object(voice_match, "features", side_effect=fake_features):
                for _ in range(60):
                    accumulator.add(chunk)
                snapshot_at_limit = accumulator.snapshot()
                self.assertEqual(snapshot_at_limit.sample_count, MAX_FEATURE_SAMPLES)
                self.assertIsNotNone(snapshot_at_limit.features)
                self.assertEqual(
                    snapshot_at_limit.features.shape[0], MAX_FEATURE_FRAMES
                )
                accumulator.add(chunk)
                over_limit = accumulator.snapshot()
        self.assertIsNone(over_limit.features)
        self.assertGreater(over_limit.sample_count, MAX_FEATURE_SAMPLES)

    def test_module_exception_degrades_without_crashing(self):
        accumulator = InputHealthAccumulator()
        with patch.object(
            input_health, "_load_voice_module", return_value=None
        ):
            accumulator.add(self._pcm(1600))
        self.assertIsNone(accumulator.snapshot().features)

        accumulator = InputHealthAccumulator()
        with patch.object(
            voice_match, "load_templates", side_effect=RuntimeError("broken")
        ):
            accumulator.add(self._pcm(1600))
        self.assertIsNone(accumulator.snapshot().features)
        self.assertEqual(accumulator.snapshot().sample_count, 1600)

        accumulator = InputHealthAccumulator()
        templates = {"子agent": np.ones((6, 4), np.float32)}
        with patch.object(voice_match, "load_templates", return_value=templates):
            with patch.object(
                voice_match, "features", side_effect=RuntimeError("broken")
            ):
                accumulator.add(self._pcm(1600))
                self.assertIsNone(accumulator.snapshot().features)
                accumulator.add(self._pcm(1600))
                self.assertEqual(accumulator.snapshot().sample_count, 3200)

    def test_pending_feature_bytes_are_bounded(self):
        features = np.ones((100, 4), np.float32)
        self.assertEqual(features.nbytes, 1600)
        snapshot = InputHealth(0.1, 0.05, 4800, features=features)
        record_input_health("t1", snapshot, max_feature_bytes=3200)
        record_input_health("t2", snapshot, max_feature_bytes=3200)
        self.assertEqual(pending_input_health_count(), 2)
        self.assertEqual(pending_feature_bytes(), 3200)

        record_input_health("t3", snapshot, max_feature_bytes=3200)
        self.assertEqual(pending_input_health_count(), 2)
        self.assertLessEqual(pending_feature_bytes(), 3200)
        self.assertIsNone(peek_input_health("t1"))
        self.assertIsNotNone(peek_input_health("t3"))

        pop_input_health("t2")
        self.assertEqual(pending_feature_bytes(), 1600)
        clear_input_health()
        self.assertEqual(pending_feature_bytes(), 0)

        stripped = record_input_health(
            "oversized", snapshot, max_feature_bytes=100
        )
        self.assertIsNone(stripped.features)
        self.assertEqual(peek_input_health("oversized").peak, snapshot.peak)
        self.assertEqual(pending_feature_bytes(), 0)


class _NullConsole:
    def print(self, *args, **kwargs):
        return None

    def line(self):
        return None


class _Logger:
    def debug(self, *args, **kwargs):
        return None

    def info(self, *args, **kwargs):
        return None

    def warning(self, *args, **kwargs):
        return None


class _Phoneme:
    def __init__(self, events, transform=None, targets=("子agent", "主agent", "design", "SVN")):
        self.events = events
        self.transform = transform
        self.literal_targets = targets
        self.hotwords = {term: [] for term in targets}

    def correct(self, text, k=10):
        self.events.append(("phoneme", text))
        return SimpleNamespace(
            text=self.transform(text) if self.transform else text,
            matches=[],
            similars=[],
        )


class _Rule:
    def substitute(self, text):
        return text


class _Hotword:
    def __init__(self, events, transform=None):
        self.events = events
        self.phoneme = _Phoneme(events, transform)
        self.rule = _Rule()

    def corrected_with_context(self, text):
        return text

    def correct_with_context(self, text):
        self.events.append(("context", text))
        return text

    def observe_context(self, text):
        self.events.append(("observe", text))

    def get_phoneme_corrector(self):
        return self.phoneme

    def get_rule_corrector(self):
        return self.rule


class _Output:
    def __init__(self):
        self.outputs = []

    async def output(self, text, paste=None):
        self.outputs.append(text)


class _LLM:
    async def process_and_output(self, text, paste=None, matched_hotwords=None):
        return None


class _State:
    def __init__(self):
        self.websocket = None
        self.last_recognition_text = None
        self.last_output_text = None

    def pop_audio_file(self, task_id):
        return None

    def set_output_text(self, text):
        self.last_output_text = text


class _Stream:
    def observe_recognition_result(self, text):
        return None


class _Diary:
    def write(self, *args, **kwargs):
        return None


class _App:
    def __init__(self, hotword, events=None):
        self.state = _State()
        self.stream = _Stream()
        self.ws = SimpleNamespace(is_connected=False)
        self.hotword = hotword
        self.output = _Output()
        self.llm = _LLM()
        self.diary = _Diary()


@contextmanager
def _patched_config(**overrides):
    values = {
        "hot": True,
        "traditional_convert": False,
        "llm_enabled": False,
        "save_audio": False,
        "paste": True,
        "paste_apps": [],
        "enter_apps": [],
    }
    values.update(overrides)
    with ExitStack() as stack:
        for name, value in values.items():
            stack.enter_context(patch.object(Config, name, value))
        yield


class ResultProcessorVoiceRescueTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        clear_input_health()
        self.events = []
        self.hotword = _Hotword(self.events)
        self.app = _App(self.hotword)
        self.patches = [
            patch.object(rp, "logger", _Logger()),
            patch.object(rp, "console", _NullConsole()),
            patch.object(
                rp, "get_active_window_info", lambda: {"process_name": "notepad.exe"}
            ),
            patch.object(rp, "broadcast_output_udp", lambda text: None),
            patch.object(rp, "record_output", lambda task_id, text: None),
        ]
        for patcher in self.patches:
            patcher.start()

    def tearDown(self):
        for patcher in reversed(self.patches):
            patcher.stop()
        clear_input_health()

    def _message(self, task_id, text):
        return RecognitionMessage(
            task_id=task_id,
            is_final=True,
            duration=1.0,
            time_start=100.0,
            time_submit=100.4,
            time_complete=100.5,
            text=text,
        )

    async def test_rescue_runs_before_context_with_raw_text_and_same_task_features(self):
        features = _features()
        templates = _templates("子agent")
        record_input_health(
            "same-task",
            InputHealth(0.1, 0.05, 4800, features=features),
        )
        calls = []

        def fake_rescue(text, terms, features_array, loaded_templates):
            calls.append((text, terms, features_array, loaded_templates))
            self.events.append(("rescue", text))
            return "子agent去干个活"

        with _patched_config(hot=True):
            with patch.object(
                rp.voice_rescue, "load_templates_cached", return_value=templates
            ):
                with patch.object(
                    rp.voice_rescue, "rescue", side_effect=fake_rescue
                ):
                    processor = rp.ResultProcessor(self.app)
                    await processor._handle_message(
                        self._message("same-task", "Z 一群头去干个活")
                    )

        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "Z 一群头去干个活")
        self.assertEqual(calls[0][1], ("子agent", "主agent", "design", "SVN"))
        self.assertIs(calls[0][2], features)
        self.assertIs(calls[0][3], templates)
        self.assertLess(
            self.events.index(("rescue", "Z 一群头去干个活")),
            self.events.index(("context", "子agent去干个活")),
        )
        self.assertEqual(self.app.output.outputs, ["子agent去干个活"])

    async def test_no_rescue_when_task_mismatch_silent_or_hot_disabled(self):
        features = _features()
        templates = _templates("子agent")
        record_input_health(
            "other-task", InputHealth(0.1, 0.05, 4800, features=features)
        )
        rescue_mock = Mock(return_value="不应调用")
        with _patched_config(hot=True):
            with patch.object(
                rp.voice_rescue, "load_templates_cached", return_value=templates
            ):
                with patch.object(rp.voice_rescue, "rescue", rescue_mock):
                    processor = rp.ResultProcessor(self.app)
                    await processor._handle_message(
                        self._message("same-task", "子眼群")
                    )
        rescue_mock.assert_not_called()
        self.assertEqual(self.app.output.outputs, ["子眼群"])

        # 静音任务在救援前已按空结果返回。
        record_input_health(
            "silent", InputHealth(0.0, 0.0, 4800, features=features)
        )
        with _patched_config(hot=True):
            with patch.object(rp.voice_rescue, "rescue", rescue_mock):
                processor = rp.ResultProcessor(self.app)
                await processor._handle_message(self._message("silent", "子眼群"))
        rescue_mock.assert_not_called()

        # Config.hot 关闭时不启用救援。
        record_input_health(
            "hot-off", InputHealth(0.1, 0.05, 4800, features=features)
        )
        with _patched_config(hot=False):
            with patch.object(rp.voice_rescue, "rescue", rescue_mock):
                processor = rp.ResultProcessor(self.app)
                await processor._handle_message(
                    self._message("hot-off", "子眼群")
                )
        rescue_mock.assert_not_called()

    async def test_rescue_exception_falls_back_to_original_flow(self):
        record_input_health(
            "err", InputHealth(0.1, 0.05, 4800, features=_features())
        )
        with _patched_config(hot=True):
            with patch.object(
                rp.voice_rescue,
                "load_templates_cached",
                return_value=_templates("子agent"),
            ):
                with patch.object(
                    rp.voice_rescue,
                    "rescue",
                    side_effect=RuntimeError("module failure"),
                ):
                    processor = rp.ResultProcessor(self.app)
                    await processor._handle_message(self._message("err", "子眼群"))
        self.assertEqual(self.app.output.outputs, ["子眼群"])


if __name__ == "__main__":
    unittest.main()
