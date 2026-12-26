# coding: utf-8
"""
音频录制模块

提供 AudioRecorder 类用于管理录音会话，包括开始录音、
发送音频数据到服务端、结束录音等功能。
"""

from __future__ import annotations

import base64
import math
import uuid
from typing import TYPE_CHECKING, Optional

import numpy as np
import websockets

from config_client import ClientConfig as Config
from core.client.state import console
from core.client.audio.file_manager import AudioFileManager
from core.client.connection import WebSocketManager
from core.protocol import AudioMessage
from . import logger
from .input_health import InputHealthAccumulator, record_input_health

if TYPE_CHECKING:
    from core.client.state import ClientState
    from core.client.app import CapsWriterClient


# ---------------------------------------------------------------------------
# PCM 预处理：48 kHz -> 16 kHz 流式降采样与双声道混合
# ---------------------------------------------------------------------------

_INPUT_SAMPLE_RATE = 48000
_OUTPUT_SAMPLE_RATE = 16000
_DECIMATION_FACTOR = _INPUT_SAMPLE_RATE // _OUTPUT_SAMPLE_RATE

# 低开销线性相位 FIR：41 抽头，通带（语音频段）基本保持幅度，
# 8 kHz 以上阻带足以抑制 48k -> 16k 抽取时的混叠。
_ANTIALIAS_TAPS = 41
_ANTIALIAS_CUTOFF_HZ = 6200.0
_ANTIALIAS_BETA = 5.0
_FIR_HISTORY_LENGTH = _ANTIALIAS_TAPS - 1


def _build_antialias_fir() -> np.ndarray:
    """构造归一化的 Kaiser 窗 sinc 低通滤波器，直流增益为 1。"""
    n = np.arange(_ANTIALIAS_TAPS, dtype=np.float64) - (_ANTIALIAS_TAPS - 1) / 2.0
    fc = _ANTIALIAS_CUTOFF_HZ / _INPUT_SAMPLE_RATE
    h = 2.0 * fc * np.sinc(2.0 * fc * n)
    h *= np.kaiser(_ANTIALIAS_TAPS, _ANTIALIAS_BETA)
    h /= np.sum(h)
    return h.astype(np.float32)


_ANTIALIAS_FIR = _build_antialias_fir()
_ANTIALIAS_FIR_REVERSED = np.ascontiguousarray(_ANTIALIAS_FIR[::-1], dtype=np.float32)

# 双声道状态判定阈值。普通立体声始终走均值混合；只有明确的单边缺声或
# 反相才退回单声道，并用滞回避免阈值附近来回跳动。
_SILENCE_POWER = 1e-12
_ABSENT_ENERGY_RATIO = 1e-3      # 弱声道能量低于强声道 -30 dB：视为缺声
_ABSENT_RECOVERY_RATIO = 1e-2    # 已锁定有效声道后，恢复到 -20 dB 才回到均值
_ANTIPHASE_ENTER_CORR = -0.6
_ANTIPHASE_EXIT_CORR = -0.3
_ANTIPHASE_SWITCH_RATIO = 2.0    # 反相时仅当另一声道强 3 dB 才切换


class PCMStreamProcessor:
    """
    有状态的 48 kHz 音频流预处理。

    输入支持一维单声道或 ``(frames, channels)`` 的二维数组，输出始终为
    16 kHz、float32 的单声道一维数组。

    - 降采样使用跨分块保留历史的状态化 FIR，输出采样严格对齐全局
      ``sample_index % 3 == 0``，因此分块处理与整段处理一致，长度与
      ``input[::3]`` 相同（``ceil(frames / 3)``）。
    - 双声道在普通情况下取平均；单边缺声或反相时保留有效声道，并用
      滞回状态避免正常双声道在分块间跳动。
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        """清空录音会话内的滤波历史与声道状态。"""
        self._history = np.zeros(_FIR_HISTORY_LENGTH, dtype=np.float32)
        self._phase = 0
        self._mix_mode = 'normal'
        self._anti_phase = False

    def process(self, data: np.ndarray) -> np.ndarray:
        """处理一个 PCM 分块，返回 16 kHz float32 单声道分块。"""
        samples = np.asarray(data)
        if samples.size == 0:
            return np.empty(0, dtype=np.float32)

        if samples.dtype != np.float32:
            samples = samples.astype(np.float32)

        if samples.ndim == 1:
            mono = samples
        elif samples.ndim == 2:
            channels = samples.shape[1]
            if channels == 1:
                mono = samples[:, 0]
            elif channels == 2:
                mono = self._mix_stereo(samples)
            else:
                # 设备正常情况下只会是一或两个声道；多于两个声道时
                # 退化为安全的平均混合。
                mono = np.mean(samples, axis=1, dtype=np.float64).astype(np.float32)
        else:
            raise ValueError(f"不支持的 PCM 数组维度: {samples.ndim}")

        if mono.ndim != 1:
            mono = mono.reshape(-1)
        if mono.size == 0:
            return np.empty(0, dtype=np.float32)
        return self._filter_and_decimate(mono)

    def _mix_stereo(self, samples: np.ndarray) -> np.ndarray:
        """带滞回状态的双声道混合，返回单声道 float32。"""
        frames = samples.shape[0]
        left = samples[:, 0]
        right = samples[:, 1]
        left64 = left.astype(np.float64, copy=False)
        right64 = right.astype(np.float64, copy=False)

        el = float(np.dot(left64, left64)) / frames
        er = float(np.dot(right64, right64)) / frames
        max_energy = max(el, er)
        if max_energy <= _SILENCE_POWER:
            # 整块静音不改变声道锁定状态，避免静音后重新抖动。
            return np.zeros(frames, dtype=np.float32)

        min_energy = min(el, er)
        mode = self._mix_mode
        anti_phase = self._anti_phase

        if min_energy <= max_energy * _ABSENT_ENERGY_RATIO:
            # 明确单边缺声时退出反相状态，由下面的滞回逻辑锁定有效声道。
            anti_phase = False
        else:
            cross = float(np.dot(left64, right64)) / frames
            corr = cross / math.sqrt(max(el * er, 1e-30))
            if anti_phase:
                if corr >= _ANTIPHASE_EXIT_CORR:
                    anti_phase = False
            elif corr <= _ANTIPHASE_ENTER_CORR:
                anti_phase = True

        if anti_phase:
            if mode == 'left':
                if er > el * _ANTIPHASE_SWITCH_RATIO:
                    mode = 'right'
            elif mode == 'right':
                if el > er * _ANTIPHASE_SWITCH_RATIO:
                    mode = 'left'
            else:
                mode = 'left' if el >= er else 'right'
        else:
            if mode == 'left':
                if er > el * _ABSENT_RECOVERY_RATIO:
                    mode = 'normal'
            elif mode == 'right':
                if el > er * _ABSENT_RECOVERY_RATIO:
                    mode = 'normal'
            else:
                if er <= el * _ABSENT_ENERGY_RATIO:
                    mode = 'left'
                elif el <= er * _ABSENT_ENERGY_RATIO:
                    mode = 'right'

        self._mix_mode = mode
        self._anti_phase = anti_phase

        if mode == 'left':
            return left
        if mode == 'right':
            return right
        return ((left64 + right64) * 0.5).astype(np.float32)

    def _filter_and_decimate(self, mono: np.ndarray) -> np.ndarray:
        """对单声道做状态化 FIR 滤波并按全局相位每 3 点抽取 1 点。"""
        frames = mono.shape[0]
        extended = np.concatenate((self._history, mono))

        offset = (-self._phase) % _DECIMATION_FACTOR
        if offset >= frames:
            output = np.empty(0, dtype=np.float32)
        else:
            positions = np.arange(offset, frames, _DECIMATION_FACTOR, dtype=np.intp)
            windows = np.lib.stride_tricks.sliding_window_view(
                extended, _ANTIALIAS_TAPS
            )[positions]
            output = (windows @ _ANTIALIAS_FIR_REVERSED).astype(np.float32, copy=False)

        self._history = extended[-_FIR_HISTORY_LENGTH:].copy()
        self._phase = (self._phase + frames) % _DECIMATION_FACTOR
        return output


# 日志记录器


class AudioRecorder:
    """
    音频录制器

    管理一次完整的录音会话，包括：
    - 从音频流接收数据
    - 可选地保存到本地文件
    - 将音频数据发送到识别服务端
    """

    def __init__(self, app: CapsWriterClient):
        """
        初始化录制器

        Args:
            app: 客户端 App 实例
        """
        self.app = app
        self.task_id: Optional[str] = None
        self._file_manager: Optional[AudioFileManager] = None
        self._start_time: float = 0.0
        self._duration: float = 0.0
        self._cache: list = []
        self._recording_epoch: Optional[int] = None
        self._pcm = PCMStreamProcessor()
        self._input_health = InputHealthAccumulator()
        self._session_active = False
        self._audio_file_created = False
        self._audio_file_finished = False

    @property
    def state(self) -> ClientState:
        """快捷访问状态单例"""
        return self.app.state

    @property
    def _ws_manager(self) -> WebSocketManager:
        """快捷访问桥接到 app.ws"""
        return self.app.ws

    async def _send_message(self, message: AudioMessage) -> bool:
        """发送消息到服务端，返回是否发送成功。"""
        if not self._ws_manager.is_connected:
            if message.is_final:
                self.state.pop_audio_file(message.task_id)
                console.print('    服务端未连接，无法发送\n')
                logger.warning("服务端未连接，无法发送音频数据")
            return False

        # 使用 WebSocketManager 发送协议消息
        success = await self._ws_manager.send(message)
        if not success and message.is_final:
            self.state.pop_audio_file(message.task_id)
            # 具体错误日志由 WebSocketManager 记录
        return bool(success)

    def _build_message(self, data: str, is_final: bool) -> AudioMessage:
        """构造麦克风音频协议消息。"""
        return AudioMessage(
            task_id=self.task_id,
            source='mic',
            data=data,
            is_final=is_final,
            time_start=self._start_time,
            seg_duration=Config.mic_seg_duration,
            seg_overlap=Config.mic_seg_overlap,
            context=Config.context,
            language=Config.language,
        )

    def _reset_session_audio_state(self) -> None:
        """重置一次录音会话的缓存、降采样器与文件状态。"""
        self._cache = []
        self._pcm.reset()
        self._input_health.reset()
        self._session_active = False
        self._audio_file_created = False
        self._audio_file_finished = False

    def _start_session(self, task: dict) -> None:
        """收到 begin 后开启新会话，隔离上一次录音的残留状态。"""
        if self._file_manager is not None and not self._audio_file_finished:
            try:
                self._file_manager.finish()
            except Exception as exc:
                logger.debug(f"关闭上一会话音频文件失败: {exc}")
        self._start_time = float(task.get('time', 0.0))
        epoch = getattr(getattr(self.app, 'stream', None), 'stream_epoch', None)
        self._recording_epoch = epoch if isinstance(epoch, int) else None
        self._duration = 0.0
        self._cache = []
        self._pcm.reset()
        self._input_health.reset()
        self._session_active = True
        self._audio_file_created = False
        self._audio_file_finished = False
        self._file_manager = AudioFileManager() if Config.save_audio else None

    def _take_cached_data(self, data: np.ndarray) -> np.ndarray:
        """合并阈值前缓存与本块数据，并清空缓存。"""
        if not self._cache:
            return data
        self._cache.append(data)
        combined = np.concatenate(self._cache, axis=0)
        self._cache.clear()
        return combined

    async def _emit_audio_data(self, data: np.ndarray) -> None:
        """保存原始音频并把 16 kHz 单声道结果按顺序发送到服务端。"""
        audio = np.asarray(data)
        if audio.size == 0:
            return

        if audio.ndim == 1:
            frames = int(audio.shape[0])
            channels = 1
        elif audio.ndim == 2:
            frames = int(audio.shape[0])
            channels = int(audio.shape[1])
        else:
            raise ValueError(f"不支持的音频数组维度: {audio.ndim}")
        if frames == 0:
            return

        # 首次真正有音频时才创建文件；阈值内直接结束的短录音也会在这里补建。
        if (
            Config.save_audio
            and self._file_manager is not None
            and not self._audio_file_created
        ):
            file_path, _ = self._file_manager.create(max(1, channels), self._start_time)
            self._audio_file_created = True
            self.state.register_audio_file(self.task_id, file_path)
            logger.debug(f"创建音频文件: {file_path}")

        self._duration += frames / float(_INPUT_SAMPLE_RATE)

        if Config.save_audio and self._file_manager is not None:
            self._file_manager.write(audio)

        mono = self._pcm.process(audio)
        encoded = base64.b64encode(
            np.ascontiguousarray(mono, dtype=np.float32).tobytes()
        ).decode('utf-8')
        try:
            send_result = await self._send_message(
                self._build_message(encoded, is_final=False)
            )
        except Exception as exc:
            # 与原先后台发送任务的容错保持一致：单次发送失败不应中断整段录音。
            logger.error(f"发送音频数据失败: {exc}", exc_info=True)
        else:
            # 健康统计只覆盖最终实际发给 ASR 的 16 kHz float PCM，不保留音频。
            if mono.size > 0 and send_result is not False:
                self._input_health.add(mono)

    def _finish_audio_file(self) -> None:
        """幂等结束音频文件写入。"""
        if self._file_manager is not None and not self._audio_file_finished:
            self._file_manager.finish()
            self._audio_file_finished = True
            logger.debug("完成音频文件写入")

    async def record_and_send(self) -> None:
        """
        录音并发送数据

        从队列中读取音频数据，保存到文件（如果启用），
        并发送到服务端进行识别。
        """
        try:
            # 生成唯一任务 ID
            self.task_id = str(uuid.uuid1())
            logger.debug(f"创建录音任务，任务ID: {self.task_id}")

            self._start_time = 0.0
            self._duration = 0.0
            self._recording_epoch = None
            self._reset_session_audio_state()
            self._file_manager = None

            # 从队列读取数据
            while task := await self.state.queue_in.get():
                self.state.queue_in.task_done()

                if task['type'] == 'begin':
                    self._start_session(task)
                    logger.debug(f"录音开始，时间戳: {self._start_time}")

                elif task['type'] == 'data':
                    # 丢弃 begin 之前的残留帧以及旧音频流代次遗留的帧，避免污染本次录音。
                    if not self._session_active:
                        continue
                    task_epoch = task.get('_epoch')
                    if (
                        isinstance(task_epoch, int)
                        and self._recording_epoch is not None
                        and task_epoch != self._recording_epoch
                    ):
                        continue
                    data = task.get('data')
                    if data is None:
                        continue
                    chunk = np.asarray(data)
                    if chunk.size == 0:
                        continue

                    event_time = task.get('time', self._start_time)
                    # 在阈值之前积攒音频数据
                    if event_time - self._start_time < Config.threshold:
                        self._cache.append(chunk)
                        continue

                    # 获取音频数据
                    merged = self._take_cached_data(chunk)

                    # 保存并发送音频数据用于识别
                    await self._emit_audio_data(merged)

                elif task['type'] == 'finish':
                    # 如果有缓存的数据未发送，先按顺序发送缓存，再发送最终消息。
                    if self._session_active and self._cache:
                        merged = np.concatenate(self._cache, axis=0)
                        self._cache.clear()
                        await self._emit_audio_data(merged)

                    # 完成写入本地文件
                    self._finish_audio_file()

                    console.print(f'任务标识：{self.task_id}')
                    console.print(f'    录音时长：{self._duration:.2f}s')
                    logger.info(f"录音任务完成，任务ID: {self.task_id}, 时长: {self._duration:.2f}s")

                    # 发送 final 前写入有界内存，供结果处理器按 task_id 取出。
                    health = self._input_health.snapshot()
                    if self.task_id:
                        record_input_health(self.task_id, health)
                    if health.is_silent:
                        logger.warning(
                            f"CW_INPUT_SILENT peak={health.peak:.6f} rms={health.rms:.6f} "
                            f"task_id={self.task_id} duration={self._duration:.2f}s"
                        )
                    else:
                        logger.info(
                            f"CW_INPUT_SIGNAL peak={health.peak:.6f} rms={health.rms:.6f} "
                            f"task_id={self.task_id} duration={self._duration:.2f}s"
                        )

                    # 告诉服务端音频片段结束了
                    final_message = self._build_message('', is_final=True)
                    try:
                        await self._send_message(final_message)
                    except Exception as exc:
                        logger.error(f"发送录音结束消息失败: {exc}", exc_info=True)
                    self._session_active = False
                    break

        except Exception as e:
            logger.error(f"录音任务错误: {e}", exc_info=True)
        finally:
            # 会话被取消或异常退出时也不能把缓存/滤波器状态留给下一次录音。
            try:
                self._finish_audio_file()
            except Exception as e:
                logger.debug(f"结束音频文件写入时发生错误: {e}")
            self._cache.clear()
            self._pcm.reset()
            self._session_active = False

    def get_file_manager(self) -> Optional[AudioFileManager]:
        """获取当前的文件管理器"""
        return self._file_manager
