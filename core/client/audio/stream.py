# coding: utf-8
"""
音频流管理模块

提供 AudioStreamManager 类用于管理音频输入流，包括流的创建、
启动、停止和设备检测。
"""

from __future__ import annotations

import asyncio
import queue
import time
import threading
from typing import TYPE_CHECKING, Optional

import numpy as np
import sounddevice as sd

from core.client.state import console
from .devices import input_candidates, is_remote_session, preferred_input_device
from .device_events import (
    AudioEndpointEvent,
    CAPTURE_FLOW_ID,
    DEVICE_STATE_ACTIVE,
    create_audio_endpoint_watcher,
)
from . import logger

if TYPE_CHECKING:
    from core.client.state import ClientState
    from ..app import CapsWriterClient


class AudioStreamManager:
    """
    音频流管理器

    负责管理音频输入流的生命周期，包括：
    - 检测和选择音频设备
    - 创建和启动音频流
    - 处理音频数据回调
    - 流的重启和关闭

    Attributes:
        state: 客户端状态实例
        sample_rate: 采样率（默认 48000Hz）
        block_duration: 每个数据块的时长（秒，默认 0.05s）
    """

    EMPTY_RESULT_REOPEN_THRESHOLD = 3
    SAMPLE_RATE = 48000
    BLOCK_DURATION = 0.05  # 50ms
    DEVICE_MONITOR_INTERVAL = 5.0
    DEVICE_RETRY_POLL_SECONDS = 1.0
    MIN_MONITOR_DELAY_SECONDS = 0.05
    RECONNECT_DEBOUNCE_SECONDS = 0.35
    RECONNECT_RETRY_SECONDS = 0.5
    RECONNECT_MAX_RESOLVE_ATTEMPTS = 3
    RECONNECT_BACKOFF_MAX_SECONDS = 5.0
    CALLBACK_STALL_SECONDS = 1.5
    RECORDING_REOPEN_POLL_SECONDS = 0.2
    REOPEN_COOLDOWN_SECONDS = 1.0
    REOPEN_SETTLE_SECONDS = 0.05
    MAX_QUEUED_AUDIO_CHUNKS = 80
    MAX_QUEUED_AUDIO_AGE_SECONDS = 5.0
    QUEUE_PRUNE_INTERVAL_SECONDS = 0.5

    def __init__(self, app: CapsWriterClient):
        """
        初始化音频流管理器

        Args:
            app: 客户端 App 实例
        """
        self.app = app
        self._channels = 1
        self._running = False  # 标志是否应该运行
        self._monitor_stop = threading.Event()
        self._monitor_wake = threading.Event()
        self._monitor_thread: Optional[threading.Thread] = None
        self._device_identity = None
        self._remote_session = is_remote_session()
        self._stream_lock = threading.RLock()
        self._consecutive_empty_results = 0
        self._pending_reopen_reason: Optional[str] = None
        self._endpoint_watcher = None
        self._endpoint_events: queue.SimpleQueue[AudioEndpointEvent] = queue.SimpleQueue()
        self._endpoint_active: dict[str, bool] = {}
        self._default_capture_endpoint_id: Optional[str] = None
        self._pending_reconnects: dict[str, float] = {}
        self._pending_reconnect_attempts: dict[str, int] = {}
        self._confirmed_capture_reconnects: set[str] = set()
        self._reconnect_wait_logged = False

        # 回调存活检测 / 重开节流 / 音频队列保护
        self._stream_epoch = 0
        self._last_callback_monotonic = time.monotonic()
        self._callback_count = 0
        self._overflow_epoch: Optional[int] = None
        self._finished_epoch: Optional[int] = None
        self._last_queue_prune_monotonic = float("-inf")
        self._dropped_audio_chunks = 0
        self._reopen_requests: queue.SimpleQueue[str] = queue.SimpleQueue()
        self._last_reopen_monotonic = float("-inf")
        self._next_retry_monotonic = float("-inf")
        self._reopen_failures = 0
        self._deferred_reopen_logged = False
        self._shutdown = False

    @property
    def state(self) -> ClientState:
        """快捷访问状态单例"""
        return self.app.state

    @property
    def stream_epoch(self) -> int:
        """当前音频流/回调代次，用于丢弃旧音频流遗留的帧。"""
        return self._stream_epoch

    @staticmethod
    def _is_input_overflow(status) -> bool:
        """只检查 PortAudio 的输入丢帧标志，不根据波形幅度判断静音/卡死。"""
        flag = getattr(status, "input_overflow", False)
        return isinstance(flag, (bool, int, np.bool_)) and bool(flag)

    def _audio_callback(
        self,
        indata: np.ndarray,
        frames: int,
        time_info,
        status: sd.CallbackFlags,
        _epoch: Optional[int] = None,
    ) -> None:
        """
        音频数据回调函数

        无论是否在录音、麦克风是否静音，都会刷新回调心跳。
        仅当确实没有回调时才视为流卡死；普通静音（全 0 数据）仍会持续回调。
        """
        if _epoch is not None and (_epoch != self._stream_epoch or not self._running):
            return

        now = time.monotonic()
        self._last_callback_monotonic = now
        self._callback_count += 1

        epoch = self._stream_epoch if _epoch is None else _epoch
        if self._is_input_overflow(status):
            self._note_input_overflow(epoch)

        # 只在录音状态时投递数据；静音/暂停期间仍保持回调心跳。
        if not self.state.recording:
            return

        loop = getattr(self.app, "loop", None)
        queue_in = getattr(self.state, "queue_in", None)
        if not loop or queue_in is None:
            return

        try:
            # 不能在实时回调线程直接操作 asyncio.Queue；代次在入队时再次检查。
            loop.call_soon_threadsafe(
                self._enqueue_audio_frame,
                indata.copy(),
                time.time(),
                now,
                epoch,
            )
        except RuntimeError:
            # 事件循环已关闭，忽略尾帧
            pass

    def _note_input_overflow(self, epoch: int) -> None:
        """回调丢帧时只排队请求并清理缓存，不在 PortAudio 回调线程重建。"""
        if self._overflow_epoch == epoch:
            return
        self._overflow_epoch = epoch
        self._request_reopen("音频回调检测到输入丢帧（input overflow），需要清理旧缓存并重建音频流")
        loop = getattr(self.app, "loop", None)
        queue_in = getattr(self.state, "queue_in", None)
        if loop and queue_in is not None:
            try:
                loop.call_soon_threadsafe(self._prune_audio_queue, "input_overflow")
            except RuntimeError:
                pass

    def _request_reopen(self, reason: str) -> None:
        """线程安全地排队一次安全重建请求，由监控线程合并处理。"""
        if not reason or self._shutdown:
            return
        self._reopen_requests.put(reason)
        # 同时写入便于兼容旧测试/调用方直接观察；权威队列保证不丢失。
        self._pending_reopen_reason = reason
        try:
            self._monitor_wake.set()
        except Exception:
            pass

    def _drain_reopen_requests(self) -> Optional[str]:
        latest: Optional[str] = None
        while True:
            try:
                latest = self._reopen_requests.get_nowait()
            except queue.Empty:
                break
        with self._stream_lock:
            if latest is not None:
                self._pending_reopen_reason = latest
            return self._pending_reopen_reason

    def _enqueue_audio_frame(
        self,
        data: np.ndarray,
        timestamp: float,
        captured_monotonic: float,
        epoch: int,
    ) -> None:
        """在事件循环线程内写入音频帧，并限制队列长度，避免长时积压。"""
        if epoch != self._stream_epoch:
            self._dropped_audio_chunks += 1
            return

        queue_in = getattr(self.state, "queue_in", None)
        if not isinstance(queue_in, asyncio.Queue):
            return

        now = time.monotonic()
        if now - captured_monotonic > self.MAX_QUEUED_AUDIO_AGE_SECONDS:
            self._dropped_audio_chunks += 1
            return

        qsize = self._safe_qsize(queue_in)
        if (
            qsize >= self.MAX_QUEUED_AUDIO_CHUNKS
            or now - self._last_queue_prune_monotonic >= self.QUEUE_PRUNE_INTERVAL_SECONDS
        ):
            self._prune_audio_queue("backlog")

        try:
            queue_in.put_nowait({
                "type": "data",
                "time": timestamp,
                "data": data,
                "_epoch": epoch,
                "_mono": captured_monotonic,
            })
        except asyncio.QueueFull:
            self._dropped_audio_chunks += 1

    @staticmethod
    def _safe_qsize(queue_in) -> int:
        try:
            return int(queue_in.qsize())
        except Exception:
            return 0

    def _prune_audio_queue(self, reason: str = "backlog") -> int:
        """
        清理过期、旧代次以及超限的缓冲音频帧。

        在事件循环线程中执行（或事件循环未运行时由调用线程直接执行）。
        保留 begin/finish 控制消息；存在 finish 时不丢弃当前录音的旧代次数据，
        避免重建与新录音启动之间竞态丢掉最后一段录音。
        """
        queue_in = getattr(self.state, "queue_in", None)
        if not isinstance(queue_in, asyncio.Queue):
            return 0

        now = time.monotonic()
        self._last_queue_prune_monotonic = now
        count = self._safe_qsize(queue_in)
        if count <= 0:
            return 0

        items = []
        for _ in range(count):
            try:
                item = queue_in.get_nowait()
            except asyncio.QueueEmpty:
                break
            # 平衡入队时的 unfinished_tasks，保留下来的稍后重新入队。
            try:
                queue_in.task_done()
            except ValueError:
                pass
            items.append(item)

        if not items:
            return 0

        has_finish = any(
            isinstance(item, dict) and item.get("type") == "finish"
            for item in items
        )
        current_epoch = self._stream_epoch
        kept = []
        dropped = 0
        for item in items:
            if not isinstance(item, dict) or item.get("type") != "data":
                kept.append(item)
                continue

            captured = item.get("_mono")
            age = now - captured if isinstance(captured, (int, float)) else 0.0
            if age > self.MAX_QUEUED_AUDIO_AGE_SECONDS:
                dropped += 1
                continue

            item_epoch = item.get("_epoch")
            if (
                item_epoch is not None
                and item_epoch != current_epoch
                and not has_finish
            ):
                dropped += 1
                continue
            kept.append(item)

        # 超过上限时只保留最新的音频帧，控制消息照常保留。
        data_positions = [
            index for index, item in enumerate(kept)
            if isinstance(item, dict) and item.get("type") == "data"
        ]
        excess = len(data_positions) - self.MAX_QUEUED_AUDIO_CHUNKS
        if excess > 0:
            drop_positions = set(data_positions[:excess])
            kept = [item for index, item in enumerate(kept) if index not in drop_positions]
            dropped += excess

        for item in kept:
            queue_in.put_nowait(item)

        if dropped:
            self._dropped_audio_chunks += dropped
            if reason != "backlog":
                logger.debug(f"[音频缓存] 清理 {dropped} 帧过期/积压音频数据: {reason}")
            else:
                logger.debug(f"[音频缓存] 丢弃 {dropped} 帧积压音频数据")
        return dropped

    def _schedule_audio_queue_prune(self, reason: str, *, wait: bool = False) -> None:
        """安全地在事件循环线程清理队列；事件循环未运行时直接清理。"""
        queue_in = getattr(self.state, "queue_in", None)
        if not isinstance(queue_in, asyncio.Queue):
            return
        loop = getattr(self.app, "loop", None)
        if loop is None:
            self._prune_audio_queue(reason)
            return

        current_loop = None
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        if current_loop is loop:
            if wait:
                self._prune_audio_queue(reason)
            else:
                loop.call_soon(self._prune_audio_queue, reason)
            return

        is_running = getattr(loop, "is_running", None)
        running = False
        if callable(is_running):
            try:
                running = is_running() is True
            except Exception:
                running = False
        if not running:
            self._prune_audio_queue(reason)
            return

        async def _runner():
            self._prune_audio_queue(reason)

        if wait:
            try:
                asyncio.run_coroutine_threadsafe(_runner(), loop).result(timeout=0.2)
                return
            except Exception as exc:
                logger.debug(f"[音频缓存] 等待队列清理超时/失败: {exc}")
        try:
            loop.call_soon_threadsafe(self._prune_audio_queue, reason)
        except RuntimeError:
            pass

    def _stream_stalled(self, now: Optional[float] = None) -> bool:
        """流在运行但超过阈值没有收到任何回调时判定为卡死。"""
        if not self._running or self._shutdown:
            return False
        if now is None:
            now = time.monotonic()
        return now - self._last_callback_monotonic >= self.CALLBACK_STALL_SECONDS

    def _note_start_failure(self) -> None:
        self._reopen_failures += 1
        delay = min(
            self.RECONNECT_RETRY_SECONDS * (2 ** (self._reopen_failures - 1)),
            self.RECONNECT_BACKOFF_MAX_SECONDS,
        )
        self._next_retry_monotonic = time.monotonic() + delay

    def _note_start_success(self) -> None:
        self._reopen_failures = 0
        self._next_retry_monotonic = float("-inf")
        self._last_callback_monotonic = time.monotonic()

    def _on_stream_finished(self, _epoch: Optional[int] = None) -> None:
        """音频流结束回调：只排队重建请求，禁止在 PortAudio 回调内直接重开。"""
        if _epoch is not None and (_epoch != self._stream_epoch or not self._running):
            return
        if _epoch is None and not self._running:
            return
        if self._finished_epoch == self._stream_epoch:
            return
        self._finished_epoch = self._stream_epoch
        logger.info("音频流意外结束，已排队等待在安全时机重建...")
        self._request_reopen("音频流意外结束")

    def start(self) -> Optional[sd.InputStream]:
        """
        启动音频流

        Returns:
            创建的音频输入流，如果失败返回 None
        """
        with self._stream_lock:
            if self._running:
                logger.debug("音频流已在运行，跳过启动")
                return self.state.stream

            # 先重建 PortAudio 的设备清单。RDP 断开后，长驻进程可能继续缓存
            # 已不存在的“远程音频”，只查询默认设备会永远重试同一个坏索引。
            try:
                candidates = input_candidates(refresh=True)
            except UnicodeDecodeError:
                logger.warning("无法获取麦克风设备名称（编码问题）")
                self._note_start_failure()
                return None
            except Exception as e:
                logger.error(f"检测麦克风设备失败: {e}")
                self._note_start_failure()
                return None

            if not candidates:
                logger.error("系统默认麦克风不可用，等待恢复（不会切换其他设备）")
                self._note_start_failure()
                return None

            # 候选仅含系统默认输入；打开失败时等待恢复，不能借用其他麦克风。
            last_error: Exception | None = None
            for device in candidates[:1]:
                device_index = device['index']
                self._channels = min(2, device['max_input_channels'])
                device_name = device.get('name', '未知设备')
                epoch = self._stream_epoch + 1
                self._stream_epoch = epoch
                logger.info(f"尝试输入设备: #{device_index} {device_name}, 声道数: {self._channels}")

                stream = None
                try:
                    def _callback(indata, frames, time_info, status, _callback_epoch=epoch):
                        self._audio_callback(indata, frames, time_info, status, _epoch=_callback_epoch)

                    def _finished(_finished_epoch=epoch):
                        self._on_stream_finished(_epoch=_finished_epoch)

                    stream = sd.InputStream(
                        samplerate=self.SAMPLE_RATE,
                        blocksize=int(self.BLOCK_DURATION * self.SAMPLE_RATE),
                        device=device_index,
                        extra_settings=sd.WasapiSettings(auto_convert=True) if device.get("endpoint_id") else None,
                        dtype="float32",
                        channels=self._channels,
                        callback=_callback,
                        finished_callback=_finished,
                    )
                    self._last_callback_monotonic = time.monotonic()
                    self._finished_epoch = None
                    self._overflow_epoch = None
                    stream.start()

                    self.state.stream = stream
                    self._running = True
                    self._device_identity = (device_index, device.get('name'), device.get('hostapi'), device.get('endpoint_id'))
                    self._remote_session = is_remote_session()
                    self._note_start_success()
                    if device.get('endpoint_id'):
                        self._default_capture_endpoint_id = device.get('endpoint_id')
                        self._endpoint_active[device.get('endpoint_id')] = True
                    # 一次成功的刷新/重开已覆盖此前排队的所有端点事件，避免重复重开。
                    self._pending_reconnects.clear()
                    self._pending_reconnect_attempts.clear()
                    self._confirmed_capture_reconnects.clear()
                    self._reconnect_wait_logged = False
                    if not self.app.managed:
                        console.print(f'使用音频设备：[italic]{device_name}，声道数：{self._channels}', end='\n\n')
                    logger.info(f"音频流已绑定到输入设备: #{device_index} {device_name}")
                    return stream
                except (sd.PortAudioError, ValueError) as exc:
                    last_error = exc
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass
                    logger.warning(f"输入设备 #{device_index} 无法打开，等待系统默认设备恢复: {exc}")
                except Exception as exc:
                    last_error = exc
                    if stream is not None:
                        try:
                            stream.close()
                        except Exception:
                            pass
                    logger.warning(f"创建系统默认输入流失败，等待恢复: {exc}", exc_info=True)

            logger.error(f"所有输入设备均无法打开: {last_error}")
            self._note_start_failure()
            if last_error and '-9999' in str(last_error) and not self.app.managed:
                console.print("""
[bold red]检测到麦克风被占用或权限异常（错误码 -9999）[/bold red]
请尝试以下解决方案：

  1. 设置 > 隐私和安全性 > 麦克风，将「允许桌面应用访问麦克风」打开
  2. 状态栏右下角音量图标 > 右键菜单 > 声音 > 麦克风的属性，关闭「允许应用程序独占控制该设备」
  3. 状态栏右下角音量图标 > 右键菜单 > 声音 > 麦克风的属性，关闭「增强效果」
""")
            return None

    def start_device_monitor(self) -> None:
        """每 5 秒检查一次默认输入设备，支持拔插后的自动恢复。"""
        if self._monitor_thread and self._monitor_thread.is_alive():
            return
        self._monitor_stop.clear()
        self._monitor_wake.clear()
        self._monitor_thread = threading.Thread(target=self._monitor_devices, name="mic-device-monitor", daemon=True)
        self._monitor_thread.start()
        try:
            watcher = create_audio_endpoint_watcher(self._enqueue_audio_endpoint_event)
            watcher.start()
            self._endpoint_watcher = watcher
            logger.info("[麦克风重连] Windows 音频端点监听已启动")
        except Exception as exc:
            self._endpoint_watcher = None
            logger.error(f"[麦克风重连] Windows 音频端点监听启动失败: {exc}", exc_info=True)

    def _enqueue_audio_endpoint_event(self, event: AudioEndpointEvent) -> None:
        """Core Audio 回调只入队并唤醒监控线程，不能直接重建音频流。"""
        self._endpoint_events.put(event)
        self._monitor_wake.set()

    @staticmethod
    def _endpoint_label(endpoint_id: str) -> str:
        return endpoint_id if len(endpoint_id) <= 56 else f"{endpoint_id[:28]}...{endpoint_id[-20:]}"

    def _schedule_endpoint_reconnect(self, endpoint_id: str) -> None:
        if not endpoint_id or endpoint_id in self._pending_reconnects:
            return
        self._pending_reconnects[endpoint_id] = time.monotonic() + self.RECONNECT_DEBOUNCE_SECONDS
        self._pending_reconnect_attempts[endpoint_id] = 0
        self._reconnect_wait_logged = False
        # 新端点事件意味着设备拓扑已变化，允许尽快重试而不是等待失败退避。
        self._next_retry_monotonic = float("-inf")

    def _current_endpoint_id(self) -> Optional[str]:
        identity = self._device_identity
        if isinstance(identity, tuple) and len(identity) >= 4:
            return identity[3]
        return None

    def _drain_audio_endpoint_events(self) -> None:
        """在监控线程里合并 Added/Active/DefaultChanged 等重复通知。"""
        current_endpoint = self._current_endpoint_id()
        while True:
            try:
                event = self._endpoint_events.get_nowait()
            except queue.Empty:
                return

            endpoint_id = event.endpoint_id
            if event.kind == "removed" or (
                event.kind == "state_changed" and event.state_id != DEVICE_STATE_ACTIVE
            ):
                self._endpoint_active[endpoint_id] = False
                self._pending_reconnects.pop(endpoint_id, None)
                self._pending_reconnect_attempts.pop(endpoint_id, None)
                self._confirmed_capture_reconnects.discard(endpoint_id)
                if endpoint_id and endpoint_id == current_endpoint and self._running:
                    if self.state.recording:
                        self._request_reopen("当前默认麦克风端点已断开，将在录音结束后重建音频流")
                    else:
                        logger.warning("当前默认麦克风端点已断开，停止旧音频流并等待恢复")
                        self.stop()
                        self._schedule_audio_queue_prune("endpoint_removed")
                continue

            if event.kind == "default_changed":
                if event.flow_id != CAPTURE_FLOW_ID:
                    continue
                if endpoint_id == self._default_capture_endpoint_id:
                    continue
                self._default_capture_endpoint_id = endpoint_id
                self._endpoint_active[endpoint_id] = True
                self._schedule_endpoint_reconnect(endpoint_id)
                continue

            if event.kind not in {"added", "state_changed"}:
                continue
            if event.kind == "state_changed" and event.state_id != DEVICE_STATE_ACTIVE:
                continue
            if self._endpoint_active.get(endpoint_id) is True:
                continue
            self._endpoint_active[endpoint_id] = True
            self._schedule_endpoint_reconnect(endpoint_id)

    def _next_monitor_delay(self) -> float:
        now = time.monotonic()
        pending_reopen = (
            self._pending_reopen_reason is not None
            or not self._reopen_requests.empty()
        )
        delays = []

        # 运行中按固定间隔巡检设备身份；未运行时需要更快发现设备恢复，
        # 但已有失败退避时严格服从退避时间。
        if self._running:
            delays.append(self.DEVICE_MONITOR_INTERVAL)
        elif self._next_retry_monotonic > now:
            delays.append(self._next_retry_monotonic - now)
        else:
            delays.append(self.DEVICE_RETRY_POLL_SECONDS)

        if self._pending_reconnects and self._endpoint_watcher is not None:
            next_ready = min(self._pending_reconnects.values())
            if next_ready > now:
                delays.append(next_ready - now)
            elif self.state.recording:
                # 录音中重开被安全延后，按轮询间隔检查录音是否结束，不能空转。
                delays.append(self.RECORDING_REOPEN_POLL_SECONDS)
            else:
                delays.append(self.MIN_MONITOR_DELAY_SECONDS)

        if pending_reopen:
            if self.state.recording:
                delays.append(self.RECORDING_REOPEN_POLL_SECONDS)
            else:
                next_allowed = max(
                    self._next_retry_monotonic,
                    self._last_reopen_monotonic + self.REOPEN_COOLDOWN_SECONDS,
                )
                if next_allowed > now:
                    delays.append(next_allowed - now)
                else:
                    delays.append(self.MIN_MONITOR_DELAY_SECONDS)
        elif self._running:
            # 已有待处理重建请求时，本轮到不了卡死检测，不再加入过期心跳的 0 延迟。
            remaining = self._last_callback_monotonic + self.CALLBACK_STALL_SECONDS - now
            delays.append(max(self.MIN_MONITOR_DELAY_SECONDS, remaining))

        return max(self.MIN_MONITOR_DELAY_SECONDS, min(delays))

    def _resolve_ready_capture_reconnects(self) -> None:
        """防抖结束后确认事件属于捕获端点；暂不可查询时有限重试。"""
        if self._endpoint_watcher is None:
            return
        now = time.monotonic()
        ready_ids = [
            endpoint_id
            for endpoint_id, ready_at in self._pending_reconnects.items()
            if ready_at <= now and endpoint_id not in self._confirmed_capture_reconnects
        ]
        for endpoint_id in ready_ids:
            try:
                is_capture = self._endpoint_watcher.is_capture_endpoint(endpoint_id)
            except Exception as exc:
                attempts = self._pending_reconnect_attempts.get(endpoint_id, 0) + 1
                self._pending_reconnect_attempts[endpoint_id] = attempts
                if attempts >= self.RECONNECT_MAX_RESOLVE_ATTEMPTS:
                    self._pending_reconnects.pop(endpoint_id, None)
                    self._pending_reconnect_attempts.pop(endpoint_id, None)
                    logger.warning(
                        "[麦克风重连] 无法确认重新上线端点是否为麦克风，已跳过: "
                        f"endpoint={self._endpoint_label(endpoint_id)}, error={exc}"
                    )
                else:
                    self._pending_reconnects[endpoint_id] = now + self.RECONNECT_RETRY_SECONDS
                continue

            if not is_capture:
                self._pending_reconnects.pop(endpoint_id, None)
                self._pending_reconnect_attempts.pop(endpoint_id, None)
                continue
            self._confirmed_capture_reconnects.add(endpoint_id)

    def _reopen_for_reconnected_endpoints(self) -> bool:
        """同一批重新上线的捕获端点只执行一次安全重开。"""
        self._resolve_ready_capture_reconnects()
        ready_capture_ids = [
            endpoint_id
            for endpoint_id in self._confirmed_capture_reconnects
            if self._pending_reconnects.get(endpoint_id, float("inf")) <= time.monotonic()
        ]
        if not ready_capture_ids:
            return False

        labels = ", ".join(self._endpoint_label(endpoint_id) for endpoint_id in sorted(ready_capture_ids))
        if self.state.recording:
            if not self._reconnect_wait_logged:
                logger.info(
                    "[麦克风重连] 检测到麦克风重新连接，当前正在录音，"
                    f"已挂起一次音频流重建: endpoint={labels}"
                )
                self._reconnect_wait_logged = True
            return False

        for endpoint_id in ready_capture_ids:
            self._pending_reconnects.pop(endpoint_id, None)
            self._pending_reconnect_attempts.pop(endpoint_id, None)
            self._confirmed_capture_reconnects.discard(endpoint_id)
        self._reconnect_wait_logged = False
        logger.warning(
            "[麦克风重连] 检测到麦克风重新连接，正在执行一次音频流重建: "
            f"endpoint={labels}"
        )
        self._reopen_failures = 0
        self._next_retry_monotonic = float("-inf")
        stream = self.reopen()
        if stream is None:
            logger.error("[麦克风重连] 音频流重建失败，将由设备监控继续恢复")
        else:
            logger.info("[麦克风重连] 音频流重建完成，已重新绑定可用麦克风")
        return True

    def observe_recognition_result(self, text: str) -> None:
        """记录最终识别结果，连续空结果时请求安全重建音频流。"""
        with self._stream_lock:
            if text.strip():
                self._consecutive_empty_results = 0
                return

            self._consecutive_empty_results += 1
            if self._consecutive_empty_results < self.EMPTY_RESULT_REOPEN_THRESHOLD:
                return

            self._consecutive_empty_results = 0
            self._pending_reopen_reason = (
                f"连续 {self.EMPTY_RESULT_REOPEN_THRESHOLD} 次最终识别为空，"
                "音频流可能已进入静音假健康状态"
            )
            logger.warning(f"{self._pending_reopen_reason}，将在当前录音结束后自动恢复")
        self._monitor_wake.set()

    def _process_pending_reopen(self) -> bool:
        """在监控线程中串行、限频地处理排队重建请求。"""
        with self._stream_lock:
            reason = self._drain_reopen_requests()
            if not reason or self._shutdown:
                return False

            if self.state.recording:
                if not self._deferred_reopen_logged:
                    logger.info(f"[音频流] 收到重建请求但当前正在录音，等待录音结束后执行: {reason}")
                    self._deferred_reopen_logged = True
                return False

            now = time.monotonic()
            if now < self._next_retry_monotonic:
                return False
            if now < self._last_reopen_monotonic + self.REOPEN_COOLDOWN_SECONDS:
                return False

            self._pending_reopen_reason = None
            self._deferred_reopen_logged = False

        logger.warning(f"{reason}，正在重新枚举并重建音频流")
        self.reopen()
        return True

    def _monitor_devices(self) -> None:
        while not self._monitor_stop.is_set():
            self._monitor_wake.clear()
            self._monitor_wake.wait(self._next_monitor_delay())
            if self._monitor_stop.is_set():
                break
            self._monitor_wake.clear()

            pending_reopen = (
                self._pending_reopen_reason is not None
                or not self._reopen_requests.empty()
            )
            pending_recording_wait = False
            if pending_reopen:
                if self._process_pending_reopen():
                    continue
                if not self.state.recording:
                    # 冷却或失败退避中，等下一轮定时器，不绕过限频路径。
                    continue
                pending_recording_wait = True

            self._drain_audio_endpoint_events()
            if self._reopen_for_reconnected_endpoints():
                continue

            if self._running and not pending_recording_wait and self._stream_stalled():
                self._request_reopen(
                    f"音频流超过 {self.CALLBACK_STALL_SECONDS:.1f} 秒无回调，判定为流卡死"
                )
                self._process_pending_reopen()
                continue

            if self.state.recording:
                continue

            remote_session = is_remote_session()
            if remote_session != self._remote_session:
                mode = "远程桌面" if remote_session else "本机控制台"
                logger.info(f"检测到登录会话切换为{mode}，重新枚举输入设备")
                self._remote_session = remote_session
                self.reopen()
                continue

            try:
                # 流已停止时才能安全重建 PortAudio 设备清单。
                # 这样麦克风重连后不会永久留在旧的空设备快照里。
                device = preferred_input_device(refresh=not self._running)
                if device is None:
                    raise sd.PortAudioError("未找到可用输入设备")
                identity = (device['index'], device.get('name'), device.get('hostapi'), device.get('endpoint_id'))
            except (sd.PortAudioError, ValueError):
                if self._running:
                    logger.warning("检测到麦克风已断开，等待设备重新接入")
                    self.stop()
                    self._schedule_audio_queue_prune("device_lost")
                continue
            except Exception as exc:
                logger.debug(f"检查麦克风失败，将在下一轮重试: {exc}")
                continue

            if not self._running:
                if time.monotonic() < self._next_retry_monotonic:
                    continue
                logger.info("检测到可用麦克风，自动恢复音频流")
                self.start()
            elif identity != self._device_identity:
                logger.info("默认麦克风已变化，自动重建音频流")
                self.reopen()

    def stop(self) -> None:
        """停止音频流"""
        with self._stream_lock:
            if not self._running and self.state.stream is None:
                return

            self._running = False  # 标记为停止
            self._stream_epoch += 1  # 旧流迟到的回调与旧帧全部失效
            self._last_callback_monotonic = time.monotonic()
            if self.state.stream is not None:
                try:
                    self.state.stream.close()
                    logger.debug("音频流已停止")
                except Exception as e:
                    logger.debug(f"停止音频流时发生错误: {e}")
                finally:
                    self.state.stream = None

    def shutdown(self) -> None:
        """停止监控线程和音频流，仅供应用退出时调用。"""
        self._shutdown = True
        self._pending_reopen_reason = None
        if self._endpoint_watcher is not None:
            try:
                self._endpoint_watcher.stop()
                logger.info("[麦克风重连] Windows 音频端点监听已停止")
            except Exception as exc:
                logger.warning(f"[麦克风重连] 停止 Windows 音频端点监听失败: {exc}")
            finally:
                self._endpoint_watcher = None
        self._monitor_stop.set()
        self._monitor_wake.set()
        self.stop()

    def reopen(self) -> Optional[sd.InputStream]:
        """
        重新启动音频流

        Returns:
            新创建的音频输入流
        """
        with self._stream_lock:
            if self._shutdown:
                return self.state.stream
            if self.state.recording:
                reason = self._pending_reopen_reason or "音频流重建请求"
                if "当前正在录音" not in reason:
                    reason = f"{reason}（当前正在录音，等待录音结束后重建）"
                logger.info(f"{reason}，已延后重建音频流")
                self._request_reopen(reason)
                return self.state.stream

            now = time.monotonic()
            if (
                self._last_reopen_monotonic != float("-inf")
                and now - self._last_reopen_monotonic < self.REOPEN_COOLDOWN_SECONDS
            ):
                self._request_reopen(
                    self._pending_reopen_reason or "音频流重建请求合并中，避免频繁重开"
                )
                return self.state.stream

            self._last_reopen_monotonic = now
            logger.info("正在重启音频流并重新枚举默认麦克风...")
            self.stop()
            self._schedule_audio_queue_prune("reopen", wait=True)
            time.sleep(self.REOPEN_SETTLE_SECONDS)
            if self._shutdown:
                return None
            return self.start()
