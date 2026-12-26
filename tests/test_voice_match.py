# coding: utf-8
"""voice_match 发音模板相似度库单元测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

from core.client.audio import voice_match as vm


def _noise(duration: float, amplitude: float = 0.1, seed: int = 7) -> np.ndarray:
    rng = np.random.default_rng(seed)
    n = int(vm.SAMPLE_RATE * duration)
    return (amplitude * rng.standard_normal(n)).astype(np.float32)


def _chirp(duration: float, f0: float, f1: float, amplitude: float = 0.2) -> np.ndarray:
    n = int(vm.SAMPLE_RATE * duration)
    t = np.arange(n, dtype=np.float64) / vm.SAMPLE_RATE
    phase = 2 * np.pi * (f0 * t + 0.5 * ((f1 - f0) / duration) * t * t)
    env = 0.5 + 0.5 * np.sin(2 * np.pi * 2.5 * t)
    x = amplitude * env * (0.7 * np.sin(phase) + 0.3 * np.sin(2 * phase + 0.5))
    return x.astype(np.float32)


def _tone(duration: float, freq: float = 120.0, amplitude: float = 0.3) -> np.ndarray:
    n = int(vm.SAMPLE_RATE * duration)
    t = np.arange(n, dtype=np.float64) / vm.SAMPLE_RATE
    return (amplitude * np.sin(2 * np.pi * freq * t)).astype(np.float32)


class VoiceFeaturesTest(unittest.TestCase):
    def test_shape_dtype_and_frame_normalization(self):
        pcm = _noise(0.5)
        feats = vm.features(pcm)
        self.assertEqual(feats.shape, (50, vm.FEATURE_DIM))
        self.assertEqual(feats.dtype, np.float32)
        self.assertTrue(np.isfinite(feats).all())
        self.assertLess(float(np.abs(feats.mean(axis=1)).max()), 1e-4)

    def test_empty_short_and_silence_safe(self):
        for pcm in (
            np.zeros(0, dtype=np.float32),
            np.zeros(100, dtype=np.float32),
            np.zeros(vm.SAMPLE_RATE, dtype=np.float32),
        ):
            feats = vm.features(pcm)
            self.assertEqual(feats.shape, (0, vm.FEATURE_DIM))
            self.assertEqual(feats.dtype, np.float32)

        silence = np.zeros(int(vm.SAMPLE_RATE * 0.1), dtype=np.float32)
        pcm = np.concatenate([_noise(0.1, 0.1, seed=1), silence, _noise(0.1, 0.1, seed=2)])
        feats = vm.features(pcm)
        self.assertEqual(feats.shape, (20, vm.FEATURE_DIM))

    def test_volume_invariance(self):
        pcm = _noise(0.5, amplitude=0.1)
        quiet = (pcm * 0.25).astype(np.float32)
        f_loud = vm.features(pcm)
        f_quiet = vm.features(quiet)
        self.assertEqual(f_loud.shape, f_quiet.shape)
        self.assertTrue(np.allclose(f_loud, f_quiet, atol=2e-3))
        self.assertGreater(vm.score(f_loud, f_quiet)[0], 0.999)


class VoiceScoreTest(unittest.TestCase):
    def test_exact_partial_match_finds_center(self):
        pcm = _noise(1.0, amplitude=0.1)
        full = vm.features(pcm)
        start = 1600  # 第 10 帧
        template = vm.features(pcm[start:start + 4800])  # 30 帧
        value, center = vm.score(full, template)
        self.assertIsInstance(value, float)
        self.assertIsInstance(center, float)
        self.assertGreater(value, 0.99)
        self.assertLessEqual(value, 1.0)
        self.assertAlmostEqual(center, (10 + 15) / 100, delta=0.03)

    def test_multi_speed_matching(self):
        pad = _tone(0.2)
        template = vm.features(_chirp(0.8, 300, 1800))

        slow = np.concatenate([pad, _chirp(1.0, 300, 1800), pad])
        value, center = vm.score(vm.features(slow), template)
        self.assertGreater(value, 0.9)
        self.assertAlmostEqual(center, 0.5, delta=0.05)

        fast = np.concatenate([pad, _chirp(0.64, 300, 1800), pad])
        value, center = vm.score(vm.features(fast), template)
        self.assertGreater(value, 0.9)
        self.assertAlmostEqual(center, 0.5, delta=0.05)

    def test_time_tolerance_one_frame(self):
        pcm = _noise(1.0, amplitude=0.1)
        full = vm.features(pcm)
        template = vm.features(pcm[1600:1600 + 3100])  # 19 帧，匹配段 18 帧
        value, center = vm.score(full, template)
        self.assertGreater(value, 0.95)
        self.assertAlmostEqual(center, (10 + 9) / 100, delta=0.04)

    def test_negative_examples_low_score(self):
        reverse = np.concatenate(
            [_tone(0.2), _chirp(0.8, 1800, 300), _tone(0.2)]
        )
        template = vm.features(_chirp(0.8, 300, 1800))
        self.assertLess(vm.score(vm.features(reverse), template)[0], 0.75)
        self.assertLess(vm.score(vm.features(_noise(1.0)), template)[0], 0.5)
        self.assertLess(
            vm.score(vm.features(_chirp(0.8, 300, 1800)), vm.features(_noise(0.5)))[0],
            0.5,
        )

    def test_static_channel_offset_invariance(self):
        rng = np.random.default_rng(11)
        template = rng.standard_normal((30, vm.FEATURE_DIM)).astype(np.float32)
        template -= template.mean(axis=0, keepdims=True)
        pad = rng.standard_normal((25, vm.FEATURE_DIM)).astype(np.float32)
        offset = np.linspace(-5.0, 5.0, vm.FEATURE_DIM, dtype=np.float32)

        full = np.concatenate([pad, template + offset, pad])
        value, center = vm.score(full, template + offset * 0.3)
        self.assertGreater(value, 0.99)
        self.assertAlmostEqual(center, (25 + 15) / len(full), delta=0.02)

        # 仅有相同静态声道剖面、时间模式不同的负例应低分
        static_only = np.broadcast_to(offset, (30, vm.FEATURE_DIM)).copy()
        self.assertLess(vm.score(full, static_only)[0], 0.1)

        other = rng.standard_normal((30, vm.FEATURE_DIM)).astype(np.float32)
        other -= other.mean(axis=0, keepdims=True)
        other_profile = offset + other
        other_full = np.concatenate([pad, other_profile, pad])
        self.assertLess(vm.score(other_full, template + offset)[0], 0.6)

    def test_center_radius_filter(self):
        pcm = _noise(1.0, amplitude=0.1)
        full = vm.features(pcm)
        template = vm.features(pcm[1600:1600 + 4800])
        value, center = vm.score(full, template, center=0.25, radius=0.03)
        self.assertGreater(value, 0.99)
        self.assertLessEqual(abs(center - 0.25), 0.03 + 1e-6)

        value_far, center_far = vm.score(full, template, center=0.8, radius=0.05)
        self.assertLessEqual(abs(center_far - 0.8), 0.05 + 1e-6)
        self.assertLess(value_far, 0.99)

        value_none, center_none = vm.score(full, template, center=0.01, radius=0.01)
        self.assertEqual(value_none, 0.0)
        self.assertAlmostEqual(center_none, 0.01)

    def test_empty_and_invalid_inputs_safe(self):
        template = vm.features(_noise(0.3))
        empty = np.zeros((0, vm.FEATURE_DIM), dtype=np.float32)
        self.assertEqual(vm.score(empty, template), (0.0, 0.5))
        self.assertEqual(vm.score(vm.features(_noise(1.0)), empty), (0.0, 0.5))
        full = vm.features(_noise(1.0))
        self.assertEqual(vm.score(full, template[:, :12]), (0.0, 0.5))
        self.assertEqual(vm.score(np.zeros(24, np.float32), template), (0.0, 0.5))
        self.assertEqual(
            vm.score(full, np.zeros((10, vm.FEATURE_DIM), np.float32), center=0.3),
            (0.0, 0.3),
        )
        value, center = vm.score(
            np.full((10, vm.FEATURE_DIM), np.nan, np.float32),
            np.zeros((10, vm.FEATURE_DIM), np.float32),
        )
        self.assertEqual((value, center), (0.0, 0.5))


class VoiceTemplatesTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.logs = self.root / "logs"
        self.logs.mkdir(parents=True, exist_ok=True)
        self.path = self.logs / "voice-templates.npz"
        self._patcher = patch.object(vm, "ROOT_DIR", self.root)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def test_load_valid_templates_keeps_keys_and_suffixes(self):
        keys = ["主agent", "子agent", "design", "SVN", "主agent#2"]
        arrays = {
            key: np.arange(5 * vm.FEATURE_DIM, dtype=np.float32).reshape(5, vm.FEATURE_DIM)
            for key in keys
        }
        np.savez(self.path, **arrays)
        loaded = vm.load_templates()
        self.assertEqual(set(loaded.keys()), set(keys))
        for key, expected in arrays.items():
            self.assertIsInstance(loaded[key], np.ndarray)
            self.assertEqual(loaded[key].dtype, np.float32)
            self.assertEqual(loaded[key].shape, (5, vm.FEATURE_DIM))
            np.testing.assert_allclose(loaded[key], expected)

    def test_missing_corrupt_and_empty_files(self):
        self.assertEqual(vm.load_templates(), {})
        self.path.write_bytes(b"not a npz file")
        self.assertEqual(vm.load_templates(), {})
        self.path.write_bytes(b"")
        self.assertEqual(vm.load_templates(), {})

        np.savez(self.path, bad=np.array([{"x": 1}], dtype=object))
        self.assertEqual(vm.load_templates(), {})

    def test_invalid_entries_skipped(self):
        good = np.ones((4, vm.FEATURE_DIM), dtype=np.float32)
        np.savez(
            self.path,
            good=good,
            wrong_dim=np.ones((4, 12), dtype=np.float32),
            one_dim=np.ones(vm.FEATURE_DIM, dtype=np.float32),
            nan_values=np.full((4, vm.FEATURE_DIM), np.nan, dtype=np.float32),
            int_values=np.ones((4, vm.FEATURE_DIM), dtype=np.int32),
        )
        loaded = vm.load_templates()
        self.assertEqual(set(loaded.keys()), {"good"})
        np.testing.assert_allclose(loaded["good"], good)

    def test_size_count_and_dimension_limits(self):
        arrays = {
            f"k{i}": np.ones((2, vm.FEATURE_DIM), dtype=np.float32)
            for i in range(4)
        }
        np.savez(self.path, **arrays)

        with patch.object(vm, "MAX_TEMPLATE_COUNT", 3):
            self.assertEqual(vm.load_templates(), {})
        with patch.object(vm, "MAX_TEMPLATE_FILE_BYTES", 10):
            self.assertEqual(vm.load_templates(), {})
        with patch.object(vm, "MAX_TEMPLATE_FRAMES", 1):
            self.assertEqual(vm.load_templates(), {})
        with patch.object(vm, "MAX_TEMPLATE_TOTAL_FRAMES", 7):
            self.assertEqual(vm.load_templates(), {})


if __name__ == "__main__":
    unittest.main()
