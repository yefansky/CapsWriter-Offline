# coding: utf-8
"""可选本地发音模板相似度库。

独立模块，不做任何业务判断，也不读写录音文件：
- features(pcm): 16 kHz 单声道 float32 PCM -> 10 ms 不重叠分帧的 24 维 log 梅尔谱特征。
- score(特征, 模板): 多语速滑窗去时间均值归一化互相关（NCC），返回最佳分数与归一化中心。
- load_templates(): 读取 logs/voice-templates.npz 中的模板映射。

仅依赖 numpy。所有大数组运算使用单线程 einsum / 逐元素实现，避免 BLAS 多线程开销。
"""

from __future__ import annotations

import os
from pathlib import Path

import numpy as np

from core.runtime_settings import ROOT_DIR


SAMPLE_RATE = 16000
FRAME_SAMPLES = 160  # 10 ms
N_FFT = 256
FEATURE_DIM = 24
SILENCE_RMS = 1e-4
LOG_EPS = 1e-10

# 多语速搜索范围与少量时间容忍（帧）：模板长度按 speed 缩放，窗口长度再 ±1 帧。
SPEED_MIN = 0.8
SPEED_MAX = 1.25
SPEED_STEPS = 13
TIME_TOLERANCE_FRAMES = 1

TEMPLATES_RELPATH = Path("logs") / "voice-templates.npz"
MAX_TEMPLATE_FILE_BYTES = 64 * 1024 * 1024
MAX_TEMPLATE_COUNT = 512
MAX_TEMPLATE_FRAMES = 6000
MAX_TEMPLATE_TOTAL_FRAMES = 50000
MAX_TEMPLATE_KEY_LEN = 64


def _hz_to_mel(hz: np.ndarray) -> np.ndarray:
    return 2595.0 * np.log10(1.0 + np.asarray(hz, dtype=np.float64) / 700.0)


def _mel_to_hz(mel: np.ndarray) -> np.ndarray:
    return 700.0 * (10.0 ** (np.asarray(mel, dtype=np.float64) / 2595.0) - 1.0)


def _build_mel_filterbank() -> np.ndarray:
    freqs = np.fft.rfftfreq(N_FFT, 1.0 / SAMPLE_RATE)
    edges = _mel_to_hz(
        np.linspace(_hz_to_mel(60.0), _hz_to_mel(7600.0), FEATURE_DIM + 2)
    )
    left, center, right = edges[:-2], edges[1:-1], edges[2:]
    up = (freqs[None, :] - left[:, None]) / (center - left)[:, None]
    down = (right[:, None] - freqs[None, :]) / (right - center)[:, None]
    return np.maximum(0.0, np.minimum(up, down)).astype(np.float32)


_WINDOW = np.hanning(FRAME_SAMPLES).astype(np.float32)
_MEL_FILTER = _build_mel_filterbank()


def _empty_features() -> np.ndarray:
    return np.zeros((0, FEATURE_DIM), dtype=np.float32)


def features(pcm: np.ndarray) -> np.ndarray:
    """提取 24 维 log 梅尔特征。

    输入为 16 kHz 一维 float32 PCM；按 160 点不重叠分帧，去静音帧，
    每帧再减去帧内均值以抵消整体音量差异。返回 (帧数, 24) float32。

    空样本、过短样本或全静音均安全返回形状 (0, 24) 的 float32 数组。
    """
    x = np.asarray(pcm, dtype=np.float32)
    if x.ndim != 1:
        x = x.reshape(-1)
    if x.size < FRAME_SAMPLES:
        return _empty_features()
    if not np.isfinite(x).all():
        x = np.nan_to_num(x, nan=0.0, posinf=0.0, neginf=0.0)

    n_frames = x.size // FRAME_SAMPLES
    frames = x[: n_frames * FRAME_SAMPLES].reshape(n_frames, FRAME_SAMPLES)
    rms = np.sqrt(np.mean(frames * frames, axis=1))
    frames = frames[rms >= SILENCE_RMS]
    if frames.shape[0] == 0:
        return _empty_features()

    windowed = frames * _WINDOW
    spec = np.fft.rfft(windowed, n=N_FFT, axis=1)
    power = spec.real * spec.real + spec.imag * spec.imag
    mel = np.einsum("nf,mf->nm", power, _MEL_FILTER, optimize=False)
    log_mel = np.log(mel + LOG_EPS)
    log_mel = log_mel - log_mel.mean(axis=1, keepdims=True)
    return np.ascontiguousarray(log_mel, dtype=np.float32)


def _resample_template(template: np.ndarray, length: int) -> np.ndarray:
    """沿时间轴线性重采样模板到指定帧数。"""
    src_len = template.shape[0]
    if src_len == length:
        return template
    if length == 1:
        return template.mean(axis=0, keepdims=True, dtype=np.float32)
    if src_len == 1:
        return np.repeat(template, length, axis=0)
    positions = np.linspace(0.0, src_len - 1, length, dtype=np.float32)
    lo = np.floor(positions).astype(np.intp)
    hi = np.minimum(lo + 1, src_len - 1)
    frac = (positions - lo)[:, None]
    return (template[lo] * (1.0 - frac) + template[hi] * frac).astype(np.float32)


def _clamp01(value: float) -> float:
    return 0.0 if value < 0.0 else 1.0 if value > 1.0 else float(value)


def score(
    features_array,
    template,
    center=None,
    radius: float = 1.0,
):
    """在完整特征序列中滑窗匹配模板，返回 (最佳 NCC, 最佳中心)。

    相似度为按频带减去时间均值后的归一化互相关系数（NCC），可消去静态声道
    差异；模板与窗口各自按频带去时间均值后再归一化。对 0.8~1.25 的多档语速
    将模板重采样到对应窗口长度，并对每个长度额外尝试 ±1 帧的时间容忍。
    结果限制在 0..1；最佳中心为匹配窗口中点相对全长的归一化位置 0..1。

    center 不为 None 时仅保留 |窗口中心 - center| <= radius 的候选窗口。
    无有效候选时返回 (0.0, center 或 0.5)。
    """
    fallback_center = 0.5
    if center is not None:
        try:
            center_value = float(center)
        except (TypeError, ValueError):
            center_value = float("nan")
        if np.isfinite(center_value):
            fallback_center = _clamp01(center_value)
            center_filter = fallback_center
        else:
            center_filter = None
    else:
        center_filter = None

    try:
        radius_value = float(radius)
    except (TypeError, ValueError):
        radius_value = 1.0
    if not np.isfinite(radius_value) or radius_value < 0.0:
        radius_value = 0.0 if np.isfinite(radius_value) else 1.0

    feats = np.asarray(features_array, dtype=np.float32)
    tmpl = np.asarray(template, dtype=np.float32)
    if (
        feats.ndim != 2
        or tmpl.ndim != 2
        or feats.shape[0] == 0
        or tmpl.shape[0] == 0
        or feats.shape[1] != tmpl.shape[1]
        or feats.shape[1] == 0
    ):
        return 0.0, float(fallback_center)

    if not np.isfinite(feats).all():
        feats = np.nan_to_num(feats, nan=0.0, posinf=0.0, neginf=0.0)
    if not np.isfinite(tmpl).all():
        tmpl = np.nan_to_num(tmpl, nan=0.0, posinf=0.0, neginf=0.0)

    n_frames = feats.shape[0]
    tmpl_frames = tmpl.shape[0]

    speeds = np.geomspace(SPEED_MIN, SPEED_MAX, SPEED_STEPS)
    window_lengths = set()
    for speed in speeds:
        base = int(round(tmpl_frames / float(speed)))
        for delta in (-TIME_TOLERANCE_FRAMES, 0, TIME_TOLERANCE_FRAMES):
            length = base + delta
            if 1 <= length <= n_frames:
                window_lengths.add(length)
    if not window_lengths:
        return 0.0, float(fallback_center)

    # 二维 float64 前缀和：逐帧能量（标量）与逐频带累积和，用于窗口去时间均值后的能量。
    feats64 = feats.astype(np.float64, copy=False)
    row_energy = np.einsum("nd,nd->n", feats64, feats64, optimize=False)
    energy_prefix = np.empty(n_frames + 1, dtype=np.float64)
    energy_prefix[0] = 0.0
    np.cumsum(row_energy, out=energy_prefix[1:])
    band_prefix = np.zeros((n_frames + 1, feats.shape[1]), dtype=np.float64)
    np.cumsum(feats64, axis=0, out=band_prefix[1:])
    tiny = 1e-12

    best_value = -1.0
    best_center = float(fallback_center)
    for length in sorted(window_lengths):
        n_windows = n_frames - length + 1

        # 仅计算 center 范围内候选窗口对应的切片，避免构造全量窗口。
        if center_filter is not None:
            j_start = int(np.ceil((center_filter - radius_value) * n_frames - length * 0.5 - 1e-9))
            j_stop = int(np.floor((center_filter + radius_value) * n_frames - length * 0.5 + 1e-9))
            j_start = max(0, j_start)
            j_stop = min(n_windows - 1, j_stop)
        else:
            j_start, j_stop = 0, n_windows - 1
        if j_start > j_stop:
            continue

        resized = _resample_template(tmpl, length).astype(np.float64, copy=False)
        resized = resized - resized.mean(axis=0, keepdims=True)
        tmpl_energy = float(np.einsum("wd,wd->", resized, resized, optimize=False))
        if tmpl_energy <= tiny:
            continue
        resized32 = resized.astype(np.float32)
        del resized

        segment = feats[j_start: j_stop + length]
        windows = np.lib.stride_tricks.sliding_window_view(segment, length, axis=0)
        dots = np.einsum("ndw,wd->n", windows, resized32, optimize=False)
        dots = dots.astype(np.float64, copy=False)

        # 窗口去频带时间均值后的能量：sum(f^2) - (1/L) * sum_d (sum_t f_d)^2
        window_sq = energy_prefix[length + j_start: length + j_stop + 1] - energy_prefix[j_start: j_stop + 1]
        band_sums = band_prefix[length + j_start: length + j_stop + 1] - band_prefix[j_start: j_stop + 1]
        window_energy = window_sq - np.einsum("nd,nd->n", band_sums, band_sums, optimize=False) / float(length)
        window_energy = np.maximum(window_energy, tiny)

        denom = np.sqrt(window_energy * tmpl_energy)
        similarity = dots / denom
        similarity = np.clip(
            np.nan_to_num(similarity, nan=-1.0, posinf=-1.0, neginf=-1.0),
            -1.0,
            1.0,
        )
        local_idx = int(np.argmax(similarity))
        value = float(similarity[local_idx])
        if value > best_value:
            best_value = value
            best_center = float((j_start + local_idx + length * 0.5) / n_frames)

    if not np.isfinite(best_value):
        return 0.0, float(fallback_center)
    return float(_clamp01(max(0.0, best_value))), float(_clamp01(best_center))


def load_templates() -> dict[str, np.ndarray]:
    """读取 ROOT_DIR/logs/voice-templates.npz，返回 {key: float32 ndarray}。

    key 原样保留（如 主agent、子agent、design、SVN 以及多样本 #2 后缀）。
    文件缺失、损坏、超限或含非法数组时安全返回 {}（非法维度/形状的单项被跳过）。
    """
    path = Path(ROOT_DIR) / TEMPLATES_RELPATH
    try:
        if not path.is_file():
            return {}
        file_size = os.path.getsize(path)
        if file_size <= 0 or file_size > MAX_TEMPLATE_FILE_BYTES:
            return {}
        with np.load(path, allow_pickle=False) as data:
            files = list(data.files)
            if len(files) > MAX_TEMPLATE_COUNT:
                return {}
            result: dict[str, np.ndarray] = {}
            total_frames = 0
            for key in files:
                if not isinstance(key, str) or not key or len(key) > MAX_TEMPLATE_KEY_LEN:
                    continue
                array = data[key]
                if not isinstance(array, np.ndarray) or array.ndim != 2:
                    continue
                if array.shape[1] != FEATURE_DIM:
                    continue
                n_rows = array.shape[0]
                if n_rows < 1 or n_rows > MAX_TEMPLATE_FRAMES:
                    continue
                if not np.issubdtype(array.dtype, np.floating):
                    continue
                array = np.asarray(array, dtype=np.float32)
                if not np.isfinite(array).all():
                    continue
                total_frames += n_rows
                if total_frames > MAX_TEMPLATE_TOTAL_FRAMES:
                    return {}
                result[key] = array
            return result
    except Exception:
        return {}
