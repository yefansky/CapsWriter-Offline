# coding: utf-8
"""话筒任务输入健康检查。

按任务累积最终发送给 ASR 的 16 kHz float PCM 的峰值与 RMS，只保留标量统计，
不保留任何音频数据。仅当峰值和 RMS 同时低于明确的近数字静音阈值时判定静音，
避免把正常小声说话或短词误当成静音。

存在本地发音模板时，额外按小块提取并保留最多 60 秒的声学特征（不落盘音频），
随健康快照交给结果处理做弱证据词救援；无模板、超过 60 秒或模块异常时走原流程。
"""

from __future__ import annotations

import math
import threading
from collections import OrderedDict
from dataclasses import dataclass, replace
from typing import Optional, Union

import numpy as np


# 明确的近数字静音阈值（严格小于才算静音）
SILENT_PEAK_THRESHOLD = 0.00032
SILENT_RMS_THRESHOLD = 0.00006

# 待匹配 final 结果的任务健康信息上限，避免异常/断连时无限累积
MAX_PENDING_TASKS = 128

# 声学特征保留上限：16 kHz、10 ms/帧、最多 60 秒；超过则整段跳过。
FEATURE_SAMPLE_RATE = 16000
FEATURE_FRAME_SAMPLES = 160
MAX_FEATURE_SECONDS = 60
MAX_FEATURE_SAMPLES = MAX_FEATURE_SECONDS * FEATURE_SAMPLE_RATE
MAX_FEATURE_FRAMES = (
    MAX_FEATURE_SECONDS * FEATURE_SAMPLE_RATE // FEATURE_FRAME_SAMPLES
)

# 所有 pending 任务的特征总容量上限，避免多任务残留造成内存泄漏。
MAX_PENDING_FEATURE_BYTES = 16 * 1024 * 1024


def is_silent_values(peak: float, rms: float) -> bool:
    """峰值与 RMS 同时严格低于阈值时才判定为静音。"""
    return float(peak) < SILENT_PEAK_THRESHOLD and float(rms) < SILENT_RMS_THRESHOLD


@dataclass(frozen=True)
class InputHealth:
    """单个话筒任务的输入健康快照（标量 + 可选声学特征，不包含原始音频）。"""

    peak: float
    rms: float
    sample_count: int = 0
    features: Optional[np.ndarray] = None

    @property
    def silent(self) -> bool:
        """是否满足近数字静音双阈值。"""
        return is_silent_values(self.peak, self.rms)

    @property
    def is_silent(self) -> bool:
        """兼容常见属性名。"""
        return self.silent

    @property
    def samples(self) -> int:
        """采样点数的兼容别名。"""
        return self.sample_count


def _load_voice_module():
    """延迟加载声学特征模块；不可用时返回 None。"""
    try:
        from core.client.audio import voice_match
        return voice_match
    except Exception:
        return None


class InputHealthAccumulator:
    """流式累积 16 kHz float PCM 的 peak/RMS；有模板时保留最多 60 秒特征。"""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        """清空当前任务统计与特征。"""
        self._peak = 0.0
        self._sum_squares = 0.0
        self._sample_count = 0
        self._features_chunks = []
        self._feature_frame_count = 0
        self._feature_state: Optional[bool] = None  # None=未检查, False=禁用, True=启用
        self._feature_overflow = False
        self._feature_module = None

    @property
    def peak(self) -> float:
        return self._peak

    @property
    def sample_count(self) -> int:
        return self._sample_count

    @property
    def rms(self) -> float:
        if self._sample_count <= 0:
            return 0.0
        return math.sqrt(self._sum_squares / self._sample_count)

    @property
    def silent(self) -> bool:
        return self.snapshot().silent

    @property
    def is_silent(self) -> bool:
        return self.silent

    def _clear_features(self) -> None:
        self._features_chunks = []
        self._feature_frame_count = 0

    def _disable_features(self) -> None:
        self._feature_state = False
        self._clear_features()

    def _skip_features_for_length(self) -> None:
        """长于 60 秒后整段跳过，丢弃已提取特征且不再继续提取。"""
        self._feature_overflow = True
        self._clear_features()

    def _feature_enabled(self) -> bool:
        """只在模板非空时启用特征提取；模块异常按禁用降级。"""
        if self._feature_state is not None:
            return self._feature_state
        module = _load_voice_module()
        if module is None:
            self._feature_state = False
            return False
        try:
            templates = module.load_templates()
        except Exception:
            templates = None
        if not isinstance(templates, dict) or not templates:
            self._feature_state = False
            return False
        self._feature_module = module
        self._feature_state = True
        return True

    def _add_features(self, flat: np.ndarray) -> None:
        if self._feature_overflow:
            return
        if self._sample_count > MAX_FEATURE_SAMPLES:
            self._skip_features_for_length()
            return
        if not self._feature_enabled():
            return
        module = self._feature_module
        if module is None:
            return
        try:
            raw_features = module.features(flat)
        except Exception:
            self._disable_features()
            return
        if raw_features is None:
            return
        try:
            features = np.asarray(raw_features)
        except Exception:
            self._disable_features()
            return
        if features.ndim != 2 or features.shape[1] <= 0:
            self._disable_features()
            return
        if features.shape[0] <= 0:
            return
        if self._feature_frame_count + int(features.shape[0]) > MAX_FEATURE_FRAMES:
            self._skip_features_for_length()
            return
        features = np.ascontiguousarray(features, dtype=np.float32)
        features.setflags(write=False)
        self._features_chunks.append(features)
        self._feature_frame_count += int(features.shape[0])

    def add(self, pcm) -> None:
        """累积一个实际发送给 ASR 的 16 kHz 单声道 PCM 分块。"""
        samples = np.asarray(pcm)
        if samples.size == 0:
            return

        flat = samples.reshape(-1)
        if not (
            np.issubdtype(flat.dtype, np.floating)
            or np.issubdtype(flat.dtype, np.integer)
        ):
            flat = flat.astype(np.float64)

        try:
            chunk_peak = float(np.max(np.abs(flat)))
        except (TypeError, ValueError):
            flat = flat.astype(np.float64)
            chunk_peak = float(np.max(np.abs(flat)))

        with np.errstate(over="ignore", invalid="ignore"):
            chunk_sum_squares = float(
                np.sum(np.square(flat, dtype=np.float64), dtype=np.float64)
            )

        # NaN 必须保持为非静音，不能因为比较结果而吞掉异常输入。
        if math.isnan(chunk_peak) or math.isnan(self._peak):
            self._peak = float("nan")
        else:
            self._peak = max(self._peak, chunk_peak)

        if math.isnan(chunk_sum_squares) or math.isnan(self._sum_squares):
            self._sum_squares = float("nan")
        else:
            self._sum_squares += chunk_sum_squares

        self._sample_count += int(flat.size)
        self._add_features(flat)

    def snapshot(self) -> InputHealth:
        """返回当前统计快照；有特征时连同只读特征数组一起传递。"""
        if self._sample_count <= 0:
            rms = 0.0
        else:
            rms = math.sqrt(self._sum_squares / self._sample_count)
        features = None
        if (
            not self._feature_overflow
            and self._feature_frame_count > 0
            and self._features_chunks
        ):
            try:
                merged = np.concatenate(self._features_chunks, axis=0)
                features = np.ascontiguousarray(merged, dtype=np.float32)
                features.setflags(write=False)
            except Exception:
                features = None
        return InputHealth(
            peak=float(self._peak),
            rms=float(rms),
            sample_count=int(self._sample_count),
            features=features,
        )


_pending_input_health: "OrderedDict[str, InputHealth]" = OrderedDict()
_pending_input_health_lock = threading.RLock()
_pending_feature_bytes = 0


def _features_bytes(snapshot: InputHealth) -> int:
    features = getattr(snapshot, "features", None)
    if features is None:
        return 0
    try:
        return max(0, int(features.nbytes))
    except Exception:
        try:
            return max(0, int(getattr(features, "nbytes", 0)))
        except Exception:
            return 0


def _coerce_health(health: Union[InputHealth, InputHealthAccumulator]) -> InputHealth:
    """把快照或累积器统一转换为不可变快照。"""
    if isinstance(health, InputHealth):
        return health
    if isinstance(health, InputHealthAccumulator):
        return health.snapshot()
    features = getattr(health, "features", None)
    return InputHealth(
        peak=float(getattr(health, "peak", 0.0)),
        rms=float(getattr(health, "rms", 0.0)),
        sample_count=int(getattr(health, "sample_count", 0)),
        features=features if isinstance(features, np.ndarray) else None,
    )


def record_input_health(
    task_id: Optional[str],
    health: Union[InputHealth, InputHealthAccumulator],
    *,
    max_pending: Optional[int] = None,
    max_feature_bytes: Optional[int] = None,
) -> InputHealth:
    """在发送 final 前写入有界内存，供匹配的 final 结果取出。"""
    global _pending_feature_bytes
    snapshot = _coerce_health(health)
    if task_id is None:
        return snapshot
    key = str(task_id)
    if not key:
        return snapshot

    feature_cap = (
        MAX_PENDING_FEATURE_BYTES
        if max_feature_bytes is None
        else max(0, int(max_feature_bytes))
    )
    if _features_bytes(snapshot) > feature_cap:
        snapshot = replace(snapshot, features=None)

    limit = MAX_PENDING_TASKS if max_pending is None else max(1, int(max_pending))
    with _pending_input_health_lock:
        old = _pending_input_health.pop(key, None)
        if old is not None:
            _pending_feature_bytes -= _features_bytes(old)
        _pending_input_health[key] = snapshot
        _pending_feature_bytes += _features_bytes(snapshot)
        while len(_pending_input_health) > limit:
            _, evicted = _pending_input_health.popitem(last=False)
            _pending_feature_bytes -= _features_bytes(evicted)
        while _pending_feature_bytes > feature_cap and _pending_input_health:
            _, evicted = _pending_input_health.popitem(last=False)
            _pending_feature_bytes -= _features_bytes(evicted)
        if _pending_feature_bytes < 0:
            _pending_feature_bytes = 0
    return snapshot


def pop_input_health(task_id: Optional[str]) -> Optional[InputHealth]:
    """取出并移除指定任务的输入健康快照；没有记录时返回 None。"""
    global _pending_feature_bytes
    if task_id is None:
        return None
    key = str(task_id)
    if not key:
        return None
    with _pending_input_health_lock:
        snapshot = _pending_input_health.pop(key, None)
        if snapshot is not None:
            _pending_feature_bytes -= _features_bytes(snapshot)
            if _pending_feature_bytes < 0:
                _pending_feature_bytes = 0
        return snapshot


def peek_input_health(task_id: Optional[str]) -> Optional[InputHealth]:
    """查看但不移除指定任务的输入健康快照（调试/测试用）。"""
    if task_id is None:
        return None
    key = str(task_id)
    if not key:
        return None
    with _pending_input_health_lock:
        return _pending_input_health.get(key)


def pending_input_health_count() -> int:
    """当前待匹配的任务数量。"""
    with _pending_input_health_lock:
        return len(_pending_input_health)


def pending_feature_bytes() -> int:
    """当前 pending 快照持有的特征总字节数。"""
    with _pending_input_health_lock:
        return int(_pending_feature_bytes)


def clear_input_health() -> None:
    """清空全部待匹配任务（测试/退出清理用）。"""
    global _pending_feature_bytes
    with _pending_input_health_lock:
        _pending_input_health.clear()
        _pending_feature_bytes = 0


# 兼容更直观的命名
store_input_health = record_input_health
take_input_health = pop_input_health
