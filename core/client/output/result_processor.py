# coding: utf-8
"""
识别结果处理模块

提供 ResultProcessor 类用于处理服务端返回的识别结果。
"""

from __future__ import annotations

import asyncio
import sys
import time
from typing import TYPE_CHECKING, Optional

from config_client import ClientConfig as Config
from core.client.state import console
from core.protocol import RecognitionMessage

from core.client.output.text_output import TextOutput
from core.tools.window_detector import get_active_window_info
import keyboard
from . import logger

from core.client.udp.udp_broadcaster import broadcast_output_udp
from core.tools.zhconv import convert as zhconv_convert
from core.client.audio.file_manager import AudioFileManager
from core.client.llm.llm_write_md import write_llm_md
from core.output_history import record_output
from core.client.audio.input_health import pop_input_health
from core.client.hotword import voice_rescue

if TYPE_CHECKING:
    from core.client.state import ClientState
    from core.client.app import CapsWriterClient
    from core.client.hotword.manager import HotwordManager
    from core.client.diary.diary_writer import DiaryWriter



def _estimate_tokens(text: str) -> int:
    """估算文本的 token 数"""
    if not text:
        return 0
    chinese_chars = sum(1 for c in text if '\u4e00' <= c <= '\u9fff')
    other_chars = len(text) - chinese_chars
    return int(chinese_chars / 1.5 + other_chars / 4)


async def _auto_enter(delay: float) -> None:
    """延迟发送回车键"""
    await asyncio.sleep(delay)
    keyboard.press_and_release('enter')
    logger.debug(f"自动回车已发送 (延迟 {delay}s)")


def _safe_record_output(task_id: str, text: str) -> None:
    """记录输出历史；任何故障都不能阻塞识别。"""
    try:
        record_output(task_id, text)
    except Exception:
        logger.debug("输出历史记录失败")


def _clean_output(text: str, llm=None) -> str:
    try:
        from core.runtime_settings import load_settings
        settings = load_settings()
    except Exception:
        settings = {}
    if not isinstance(settings, dict):
        settings = {}
    current = text
    if settings.get("remove_fillers") is not False and current:
        try:
            from core.client.output.fillers import clean_fillers
            cleaned = clean_fillers(current)
            if isinstance(cleaned, str):
                current = cleaned
        except Exception:
            pass
    if settings.get("text_polish") is not True:
        learning = sys.modules.get("core.polish_learning")
        if learning is not None:
            learning.learner.clear()
    elif current:
        try:
            from cw_polish import polish
            from core.polish_learning import learner
            learner.request()
            polished = polish(current, learner.snapshot())
            if (
                isinstance(polished, str)
                and polished.strip()
                and len(polished) < len(current)
            ):
                it = iter(current)
                if all(ch in it for ch in polished):
                    if llm is None:
                        current = polished
                    else:
                        old_role = llm.detect_role(current)[0]
                        new_role = llm.detect_role(polished)[0]
                        if not old_role and not new_role:
                            current = polished
        except Exception:
            pass
    return current


class ResultProcessor:
    """
    识别结果处理器
    
    负责处理服务端返回的识别结果：
    - 接收 WebSocket 消息
    - 执行热词替换
    - 可选地调用 LLM 进行润色
    - 输出最终文本
    - 保存录音和日记
    """
    
    def __init__(self, app: CapsWriterClient):
        """
        初始化结果处理器

        Args:
            app: 客户端 App 实例
        """
        self.app = app
        self._exit_event = asyncio.Event()
        self._loop = asyncio.get_running_loop()  # 保存事件循环引用

    @property
    def state(self) -> ClientState:
        """快捷访问状态单例"""
        return self.app.state

    @property
    def ws(self) -> WebSocketManager:
        """快捷访问连接管理器"""
        return self.app.ws

    @property
    def hotword(self) -> HotwordManager:
        """快捷访问热词管理器"""
        return self.app.hotword

    @property
    def output(self) -> TextOutput:
        """快捷访问文本输出器"""
        return self.app.output

    @property
    def diary(self) -> DiaryWriter:
        """快捷访问日记写入器"""
        return self.app.diary

    def request_exit(self):
        """请求退出处理循环（线程安全）"""
        logger.info("收到退出请求，设置退出事件")

        # 线程安全地设置事件
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._exit_event.set)
            logger.debug("已通过 call_soon_threadsafe 设置退出事件")
        else:
            self._exit_event.set()
            logger.debug("已直接设置退出事件")
    
    def _format_llm_result(self, llm_result) -> str:
        """格式化 LLM 结果输出"""
        polished_text = llm_result.result
        role_name = llm_result.role_name
        processed = llm_result.processed
        token_count = llm_result.token_count
        generation_time = llm_result.generation_time  # 使用生成时间（从第一个 token 开始）

        polished_text = polished_text.replace('\n', ' ').replace('\r', ' ')
        max_display_length = 50
        if len(polished_text) > max_display_length:
            polished_text = polished_text[:max_display_length] + '...'

        role_label = f'[{role_name}]' if role_name else ''
        result_text = f'[green]{polished_text}[/green]' if processed else polished_text

        if token_count == 0 and polished_text:
            token_count = _estimate_tokens(polished_text)

        # 使用生成时间计算速度（更准确）
        if processed and generation_time > 0:
            speed = token_count / generation_time if token_count > 0 else 0
            speed_label = f'    {speed:.1f} tokens/s' if speed > 0 else ''
        else:
            speed_label = ''

        return f'    模型结果{role_label}：{result_text}{speed_label}'
    
    def _log_modifier_key_state(self) -> None:
        """
        检测并记录当前按下的所有键
        
        用于调试按键卡住问题。
        """
        try:
            import keyboard
            
            # 获取所有当前按下的键
            pressed_keys = keyboard._pressed_events
            
            # if pressed_keys:
            key_names = list(pressed_keys.keys())
            logger.debug(f"当前按下的键: {key_names}")
                
        except Exception as e:
            logger.debug(f"检测按键状态失败: {e}")

    def _observe_final_text(self, text: str) -> None:
        """通知音频流管理器最终结果；空白用于保留静音假健康重连。"""
        try:
            self.app.stream.observe_recognition_result(text)
        except Exception as exc:
            logger.debug(f"观察最终识别结果失败: {exc}")

    def _archive_audio_result(
        self,
        message: RecognitionMessage,
        text: str,
    ):
        """清理任务音频映射，并保留原有录音归档与日记行为。"""
        file_path = None
        try:
            file_path = self.state.pop_audio_file(message.task_id)
        except Exception as exc:
            logger.debug(f"清理任务音频文件映射失败: {exc}")

        if not Config.save_audio:
            return None

        file_audio = None
        if file_path:
            try:
                file_manager = AudioFileManager()
                file_manager.file_path = file_path
                file_audio = file_manager.rename(text, message.time_start)
            except Exception as exc:
                logger.warning(f"录音归档重命名失败: {exc}")

        try:
            self.diary.write(text, message.time_start, file_audio)
        except Exception as exc:
            logger.warning(f"写入日记失败: {exc}")
        return file_audio

    def _registered_hot_terms(self) -> tuple:
        """取得当前已登记的热词目标词，供声学救援限定候选。"""
        try:
            corrector = self.hotword.get_phoneme_corrector()
            terms = getattr(corrector, "literal_targets", None)
            if terms is None:
                hotwords = getattr(corrector, "hotwords", None)
                if isinstance(hotwords, dict):
                    terms = hotwords.keys()
            if isinstance(terms, str):
                terms = (terms,)
            if terms is None:
                return ()
            return tuple(
                term for term in terms
                if isinstance(term, str) and term
            )
        except Exception:
            return ()

    def _voice_rescue_text(self, text: str, features_array) -> str:
        """仅对同任务且有声学特征的原始 ASR 文本做弱证据救援。"""
        if (
            not Config.hot
            or not isinstance(text, str)
            or not text.strip()
            or features_array is None
        ):
            return text
        try:
            terms = self._registered_hot_terms()
            templates = voice_rescue.load_templates_cached()
            rescued = voice_rescue.rescue(
                text, terms, features_array, templates
            )
            if isinstance(rescued, str) and rescued:
                return rescued
        except Exception:
            logger.debug("声学确认救援失败，回退原始识别文本")
        return text

    def _finish_empty_result(
        self,
        message: RecognitionMessage,
        reason: str,
        observe_text: str = "",
    ) -> None:
        """空/静音结果不进入词库、历史、剪贴板或 LLM，但保留清理与重连。"""
        self._observe_final_text(observe_text)
        self._archive_audio_result(message, "")
        logger.debug(
            f"最终识别结果按空处理，已跳过文本输出: "
            f"task_id={message.task_id}, reason={reason}"
        )
        console.line()

    async def start(self) -> None:
        """开启工作循环（含自动重联）"""
        while not self._exit_event.is_set():
            # 1. 尝试连接，失败则重试
            if not await self.ws.connect():
                await asyncio.sleep(2)
                continue

            # 2. 消息接收循环
            while not self._exit_event.is_set():
                try:
                    message = await self.ws.receive()
                    if message is None: break
                    await self._handle_message(message)
                except Exception as e:
                    logger.debug(f"连接异常中断: {e}")
                    break

            console.print(f'[bold red]已断开服务端连接[/bold red]\n')
            self._cleanup()
            

    async def _handle_message(self, message: Optional[RecognitionMessage]) -> None:
        """处理接收到的消息"""
        if message is None:
            return


        # 使用 text 字段（简单拼接结果，用于语音输入）
        text = message.text if isinstance(message.text, str) else ""
        original_text = text  # 保存原始识别结果
        delay = message.time_complete - message.time_submit

        if message.is_final:
            logger.info(f"收到最终识别结果: {text}, 时延: {delay:.2f}s")
        else:
            logger.debug(
                f"接收到识别结果，文本: {text[:50]}{'...' if len(text) > 50 else ''}, "
                f"时延: {delay:.2f}s"
            )

        # 如果非最终结果，继续等待
        if not message.is_final:
            return

        # 按 task_id 取出本任务实际发送给 ASR 的 PCM 健康统计。
        input_health = pop_input_health(message.task_id)
        if input_health is not None and input_health.is_silent:
            logger.debug(
                f"输入健康检查判定为静音，忽略识别文本: task_id={message.task_id}, "
                f"peak={input_health.peak:.6f}, rms={input_health.rms:.6f}"
            )
            self._finish_empty_result(message, reason="silent_input")
            return
        input_features = (
            getattr(input_health, "features", None)
            if input_health is not None
            else None
        )

        # 上下文排序前：仅同任务且开启热词时，对原始 ASR 文本做声学确认救援。
        base_text = original_text
        if Config.hot and original_text.strip():
            base_text = self._voice_rescue_text(original_text, input_features)
            text = base_text

        # 上下文排序纠错：仅最终结果且开启热词时，在普通纠错前执行
        if Config.hot and original_text:
            try:
                text = self.hotword.correct_with_context(base_text)
            except Exception:
                logger.debug("上下文排序纠错失败，回退原文本")
                text = base_text
            try:
                self.hotword.observe_context(original_text)
            except Exception:
                logger.debug("上下文排序观察失败")

        # 繁体转换
        if Config.traditional_convert:
            try:
                text = zhconv_convert(text, Config.traditional_locale)
            except Exception as e:
                logger.warning(f"繁体转换失败: {e}")

        # 1. 音素检索，热词替换
        hotword_start = time.monotonic()
        correction_result = self.hotword.get_phoneme_corrector().correct(text, k=10)
        if Config.hot:
            text = correction_result.text

        # 2. 去掉末尾符号
        text = TextOutput.strip_punc(text)

        # 3. 正则替换
        text = self.hotword.get_rule_corrector().substitute(text)
        hotword_elapsed = time.monotonic() - hotword_start

        # 4. 清理语气词：位于热词纠正、规则替换之后，空白收尾之前；不受热词开关影响
        hotword_text = text
        cleaned_text = _clean_output(text, self.app.llm if Config.llm_enabled else None)
        fillers_removed = cleaned_text != hotword_text
        text = cleaned_text

        # 非静音但识别为空白、或末尾符号剥离/规则替换/语气词清理后为空：按空结果收尾，
        # 不清空剪贴板、不覆盖上次文本，也不进入历史/LLM。
        if not text or not text.strip():
            if fillers_removed:
                # 仅语气词清空：保留清理，但有声语气词不累计无声重连计数
                self._finish_empty_result(
                    message,
                    reason="filler_only",
                    observe_text=original_text if original_text.strip() else "",
                )
            else:
                self._finish_empty_result(message, reason="blank_text")
            return

        self._observe_final_text(original_text if original_text.strip() else text)

        # 尝试上屏前先保存热词规则后的最终文本；即使无焦点/输出失败也能找回
        _safe_record_output(message.task_id, text)

        # 保存最近一次识别结果
        self.state.last_recognition_text = text

        # 控制台输出：时延 + 热词时延合并到一行
        hotword_label = f'  热词时延: {hotword_elapsed:.2f}s' if Config.hot else ''
        console.print(f'    转录时延：{delay:.2f}s{hotword_label}')

        # 先显示原始识别结果
        original_text_stripped = TextOutput.strip_punc(original_text)
        console.print(f'    识别结果：[green]{original_text_stripped}')

        # 如果发生了热词替换，显示替换后的结果
        if original_text_stripped != hotword_text:
            console.print(f'    热词替换：[cyan]{hotword_text}')
            logger.debug(f"热词替换后: {hotword_text[:50]}{'...' if len(hotword_text) > 50 else ''}")

        # 热词匹配情况
        matched_hotwords = correction_result.matches
        potential_hotwords = correction_result.similars

        # 1. 显示完全匹配/已替换的热词
        if matched_hotwords and Config.hot:
            # 提取热词文本 (现为 (原词, 热词, 分数))
            replaced_info = [f"{origin}->[green4]{hw}[/]" for origin, hw, score in matched_hotwords]
            console.print(f'    完全匹配：{", ".join(replaced_info)}')

        # 2. 潜在热词记录到 log
        if potential_hotwords and Config.hot:
            replaced_set = {hw for origin, hw, score in matched_hotwords}
            potential_matches = [(origin, hw, score) for origin, hw, score in potential_hotwords if hw not in replaced_set]
            if potential_matches:
                log_str = "; ".join([f"{origin}->{hw}({score:.2f})" for origin, hw, score in potential_matches])
                logger.debug(f"潜在热词: {log_str}")

        # 窗口兼容性检测
        paste = Config.paste
        process_name = get_active_window_info().get('process_name', '').lower()
        logger.debug(f"当前活动窗口: {process_name}")
        if any(app.lower() == process_name for app in Config.paste_apps):
            paste = True
            logger.debug(f"检测到兼容性应用: {process_name}，使用粘贴模式")

        # 自动回车检测
        for app, delay in Config.enter_apps:
            if app.lower() == process_name:
                asyncio.create_task(_auto_enter(delay))

        # LLM 处理和输出
        llm_result = None
        if Config.llm_enabled:
            try:
                llm_result = await self.app.llm.process_and_output(
                    text,
                    paste=paste,
                    matched_hotwords=None  # 不向 LLM 传递候选热词，避免词表提示泄漏
                )
            except Exception as e:
                logger.warning(f"LLM 处理失败: {e}")
                llm_result = None
            if llm_result is not None:
                llm_text = getattr(llm_result, "result", "")
                if isinstance(llm_text, str) and llm_text.strip():
                    _safe_record_output(message.task_id, llm_text)
        else:
            try:
                await self.output.output(text, paste=paste)
            except Exception as e:
                logger.warning(f"文本输出失败: {e}")
            self.state.set_output_text(text)
            broadcast_output_udp(text)

        # 保存录音与写入 md 文件
        file_audio = self._archive_audio_result(message, text)

        # LLM 结果显示和保存
        if Config.llm_enabled and llm_result and llm_result.processed:
            console.print(self._format_llm_result(llm_result))
            write_llm_md(
                llm_result.input_text,
                llm_result.result,
                llm_result.role_name,
                message.time_start,
                file_audio
            )

        # 检测修饰键状态（调试用）
        self._log_modifier_key_state()

        console.line()
    
    def _cleanup(self) -> None:
        """清理资源"""
        if self.state.websocket is not None:
            try:
                if self.state.websocket.closed:
                    self.state.websocket = None
                    logger.debug("WebSocket 连接已清理")
            except Exception:
                self.state.websocket = None
