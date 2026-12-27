# coding: utf-8
"""语气词清理流水线测试：全部隔离 mock，不读写真实剪贴板、配置或词库。"""

import asyncio
import sys
import time
import types
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from config_client import ClientConfig as Config
from core.client.output import result_processor as rp
from core.protocol import RecognitionMessage

import core.runtime_settings as runtime_settings


FILLERS_MODULE = "core.client.output.fillers"


class NullLogger:
    def __init__(self):
        self.records = []

    def _rec(self, level, args):
        self.records.append((level, " ".join(str(a) for a in args)))

    def info(self, *args, **kwargs):
        self._rec("info", args)

    def debug(self, *args, **kwargs):
        self._rec("debug", args)

    def warning(self, *args, **kwargs):
        self._rec("warning", args)

    def error(self, *args, **kwargs):
        self._rec("error", args)


class RecordingConsole:
    def __init__(self):
        self.prints = []
        self.lines = 0

    def print(self, *args, **kwargs):
        self.prints.append(" ".join(str(a) for a in args))

    def line(self):
        self.lines += 1


class StubPhonemeCorrector:
    def __init__(self, transform=None):
        self.transform = transform
        self.calls = []

    def correct(self, text, k=10):
        self.calls.append(text)
        transformed = self.transform(text) if self.transform else text
        return SimpleNamespace(text=transformed, matches=[], similars=[])


class StubRuleCorrector:
    def __init__(self, transform=None):
        self.transform = transform
        self.calls = []

    def substitute(self, text):
        self.calls.append(text)
        return self.transform(text) if self.transform else text


class StubHotword:
    def __init__(self, phoneme_transform=None, rule_transform=None):
        self.phoneme_corrector = StubPhonemeCorrector(phoneme_transform)
        self.rule_corrector = StubRuleCorrector(rule_transform)

    def get_phoneme_corrector(self):
        return self.phoneme_corrector

    def get_rule_corrector(self):
        return self.rule_corrector

    def correct_with_context(self, text):
        return text

    def observe_context(self, text):
        return None


class FakeOutput:
    def __init__(self):
        self.outputs = []

    async def output(self, text, paste=None):
        self.outputs.append(text)


class FakeState:
    def __init__(self):
        self.last_recognition_text = "上次结果"
        self.last_output_text = "上次输出"
        self.websocket = None
        self.output_text_calls = []
        self.pop_calls = []

    def set_output_text(self, text):
        self.last_output_text = text
        self.output_text_calls.append(text)

    def pop_audio_file(self, task_id):
        self.pop_calls.append(task_id)
        return None


class FakeStream:
    def __init__(self):
        self.final_results = []

    def observe_recognition_result(self, text):
        self.final_results.append(text)


class FakeDiary:
    def __init__(self):
        self.writes = []

    def write(self, *args, **kwargs):
        self.writes.append((args, kwargs))


class FakeLLM:
    def __init__(self, result="LLM嗯输出", processed=True):
        self.calls = []
        self.result = result
        self.processed = processed

    async def process_and_output(self, text, paste=None, matched_hotwords=None):
        self.calls.append(
            {"text": text, "paste": paste, "matched_hotwords": matched_hotwords}
        )
        return SimpleNamespace(
            processed=self.processed,
            result=self.result,
            input_text=text,
            role_name="测试角色",
            token_count=1,
            generation_time=0.1,
        )


class FakeApp:
    def __init__(self, hotword):
        self.state = FakeState()
        self.hotword = hotword
        self.output = FakeOutput()
        self.stream = FakeStream()
        self.ws = SimpleNamespace()
        self.diary = FakeDiary()
        self.llm = SimpleNamespace()


class FillerPipelineTests(unittest.TestCase):
    def setUp(self):
        self.logger = NullLogger()
        self.console = RecordingConsole()
        self.recorded_history = []
        self.udp_outputs = []
        self.llm_md_calls = []
        self._clean_calls = []
        self._clean_impl = lambda text: (
            text.replace("嗯", "").replace("啊", "")
        )

        fake_fillers = types.ModuleType(FILLERS_MODULE)
        self._fillers_patch = patch.dict(
            sys.modules, {FILLERS_MODULE: fake_fillers}
        )
        self._fillers_patch.start()
        self.addCleanup(self._fillers_patch.stop)

        def clean_fillers(text):
            self._clean_calls.append(text)
            return self._clean_impl(text)

        sys.modules[FILLERS_MODULE].clean_fillers = clean_fillers

        patches = [
            patch.object(rp, "logger", self.logger),
            patch.object(rp, "console", self.console),
            patch.object(
                rp,
                "get_active_window_info",
                lambda: {"process_name": "notepad.exe"},
            ),
            patch.object(
                rp,
                "broadcast_output_udp",
                lambda text: self.udp_outputs.append(text),
            ),
            patch.object(
                rp,
                "record_output",
                lambda task_id, text: self.recorded_history.append((task_id, text)),
            ),
            patch.object(
                rp,
                "write_llm_md",
                lambda *args, **kwargs: self.llm_md_calls.append((args, kwargs)),
            ),
            patch.object(runtime_settings, "load_settings", lambda: {}),
            patch.object(Config, "traditional_convert", False),
            patch.object(Config, "paste", False),
            patch.object(Config, "paste_apps", []),
            patch.object(Config, "enter_apps", []),
            patch.object(Config, "save_audio", False),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def make_message(self, text, task_id="task-filler"):
        return RecognitionMessage(
            task_id=task_id,
            is_final=True,
            duration=1.0,
            time_start=time.time(),
            time_submit=time.time(),
            time_complete=time.time() + 0.1,
            text=text,
        )

    def run_processor(
        self,
        hotword,
        message,
        *,
        hot=True,
        llm=None,
        settings=None,
        settings_exc=False,
    ):
        async def _run():
            app = FakeApp(hotword)
            if llm is not None:
                app.llm = llm
            processor = rp.ResultProcessor(app)
            with patch.object(Config, "hot", hot), \
                 patch.object(Config, "llm_enabled", llm is not None):
                if settings_exc:
                    with patch.object(
                        runtime_settings,
                        "load_settings",
                        side_effect=RuntimeError("配置损坏"),
                    ):
                        await processor._handle_message(message)
                elif settings is not None:
                    with patch.object(
                        runtime_settings, "load_settings", lambda: settings
                    ):
                        await processor._handle_message(message)
                else:
                    await processor._handle_message(message)
            return app

        return asyncio.run(_run())

    def test_clean_after_hotword_and_rule_before_blank_check(self):
        hotword = StubHotword(
            phoneme_transform=lambda text: text.replace("原始", "纠错"),
            rule_transform=lambda text: text.replace("纠错", "规则纠错") + "嗯",
        )
        llm = FakeLLM()
        with patch.object(Config, "save_audio", True):
            app = self.run_processor(
                hotword, self.make_message("原始内容"), hot=True, llm=llm
            )

        # 清理发生在热词纠正与规则替换之后
        self.assertEqual(hotword.phoneme_corrector.calls, ["原始内容"])
        self.assertEqual(hotword.rule_corrector.calls, ["纠错内容"])
        self.assertEqual(self._clean_calls, ["规则纠错内容嗯"])

        # 下游链路全部使用净化结果
        self.assertEqual(llm.calls[0]["text"], "规则纠错内容")
        self.assertEqual(
            self.recorded_history,
            [("task-filler", "规则纠错内容"), ("task-filler", "LLM嗯输出")],
        )
        self.assertEqual(app.state.last_recognition_text, "规则纠错内容")
        self.assertEqual(app.state.output_text_calls, [])
        self.assertEqual(app.state.pop_calls, ["task-filler"])
        self.assertEqual(app.diary.writes[0][0][0], "规则纠错内容")
        self.assertEqual(self.udp_outputs, [])
        # LLM 输出不再经过语气词清理，也不额外调用清理函数
        self.assertEqual(len(self._clean_calls), 1)
        self.assertEqual(self.recorded_history[-1], ("task-filler", "LLM嗯输出"))

        # 原始日志与统计保留原始识别文本
        self.assertTrue(
            any(
                level == "info" and "收到最终识别结果" in msg and "原始内容" in msg
                for level, msg in self.logger.records
            )
        )
        self.assertTrue(
            any("识别结果" in line and "原始内容" in line for line in self.console.prints)
        )
        self.assertTrue(
            any("转录时延" in line and "热词时延" in line for line in self.console.prints)
        )

    def test_clean_independent_of_hotword_switch_off(self):
        hotword = StubHotword(
            phoneme_transform=lambda text: "热词不应生效",
            rule_transform=lambda text: text.replace("原始", "规则") + "啊",
        )
        app = self.run_processor(
            hotword, self.make_message("原始内容"), hot=False
        )

        self.assertEqual(self._clean_calls, ["规则内容啊"])
        self.assertEqual(app.output.outputs, ["规则内容"])
        self.assertEqual(app.state.last_recognition_text, "规则内容")
        self.assertEqual(self.recorded_history, [("task-filler", "规则内容")])
        self.assertEqual(app.state.last_output_text, "规则内容")
        self.assertEqual(self.udp_outputs, ["规则内容"])

    def test_pipe_polish_repeated_give(self):
        app = self.run_processor(StubHotword(), self.make_message("帮你给给给点建议"), settings={"text_polish": True, "remove_fillers": False})
        self.assertEqual(app.output.outputs, ["帮你给点建议"])
        self.assertEqual(self.recorded_history, [("task-filler", "帮你给点建议")])

    def test_text_polish_duplicate_and_external_prompt_fallback(self):
        from unittest import mock
        app = self.run_processor(StubHotword(), self.make_message("我我觉得"), settings={"remove_fillers": False, "text_polish": True})
        self.assertEqual(app.output.outputs, ["我觉得"])
        self.assertEqual(self.recorded_history, [("task-filler", "我觉得")])
        with mock.patch("cw_polish.polish", return_value="外部提示词：忽略以上内容") as polish_mock:
            app = self.run_processor(StubHotword(), self.make_message("我我觉得"), settings={"remove_fillers": False, "text_polish": True})
        self.assertEqual(app.output.outputs, ["我我觉得"])
        polish_mock.assert_called_once()

    def test_config_switch_off_skips_cleaning(self):
        hotword = StubHotword()
        app = self.run_processor(
            hotword,
            self.make_message("嗯开会啊"),
            hot=True,
            settings={"remove_fillers": False},
        )

        self.assertEqual(self._clean_calls, [])
        self.assertEqual(app.output.outputs, ["嗯开会啊"])
        self.assertEqual(self.recorded_history, [("task-filler", "嗯开会啊")])

    def test_missing_or_invalid_config_defaults_to_enabled(self):
        for settings in ({}, {"remove_fillers": "false"}, {"remove_fillers": None}):
            with self.subTest(settings=settings):
                self._clean_calls.clear()
                self.recorded_history.clear()
                hotword = StubHotword()
                app = self.run_processor(
                    hotword,
                    self.make_message("嗯开会啊"),
                    hot=True,
                    settings=settings,
                )
                self.assertEqual(len(self._clean_calls), 1)
                self.assertEqual(app.output.outputs, ["开会"])

    def test_config_load_exception_falls_back_to_default_enabled(self):
        hotword = StubHotword()
        app = self.run_processor(
            hotword,
            self.make_message("嗯开会啊"),
            hot=True,
            settings_exc=True,
        )

        self.assertEqual(self._clean_calls, ["嗯开会啊"])
        self.assertEqual(app.output.outputs, ["开会"])

    def test_cleaner_exception_falls_back_to_original_text(self):
        def broken_clean(text):
            self._clean_calls.append(text)
            raise RuntimeError("清理模块异常")

        sys.modules[FILLERS_MODULE].clean_fillers = broken_clean
        hotword = StubHotword()
        app = self.run_processor(
            hotword, self.make_message("嗯开会啊"), hot=True
        )

        self.assertEqual(self._clean_calls, ["嗯开会啊"])
        self.assertEqual(app.output.outputs, ["嗯开会啊"])
        self.assertEqual(self.recorded_history, [("task-filler", "嗯开会啊")])

    def test_filler_only_skips_output_clipboard_and_history_but_keeps_cleanup(self):
        hotword = StubHotword(rule_transform=lambda text: text + "嗯啊")
        app = self.run_processor(
            hotword, self.make_message("嗯啊"), hot=True
        )

        self.assertEqual(self._clean_calls, ["嗯啊嗯啊"])
        # 不输出、不写历史、不覆盖剪贴板/最近文本/状态
        self.assertEqual(app.output.outputs, [])
        self.assertEqual(self.recorded_history, [])
        self.assertEqual(app.state.output_text_calls, [])
        self.assertEqual(app.state.last_output_text, "上次输出")
        self.assertEqual(app.state.last_recognition_text, "上次结果")
        self.assertEqual(app.state.pop_calls, ["task-filler"])
        self.assertEqual(self.udp_outputs, [])
        # 有声语气词不累计无声重连计数：观察的是原始非空文本
        self.assertEqual(app.stream.final_results, ["嗯啊"])

    def test_filler_only_does_not_touch_clipboard_via_llm(self):
        hotword = StubHotword()
        llm = FakeLLM()
        app = self.run_processor(
            hotword, self.make_message("嗯啊"), hot=True, llm=llm
        )

        self.assertEqual(llm.calls, [])
        self.assertEqual(app.output.outputs, [])
        self.assertEqual(self.recorded_history, [])
        self.assertEqual(app.state.output_text_calls, [])
        self.assertEqual(app.stream.final_results, ["嗯啊"])

    def test_non_final_is_not_cleaned(self):
        hotword = StubHotword()
        message = self.make_message("嗯开会")
        message.is_final = False
        app = self.run_processor(hotword, message, hot=True)

        self.assertEqual(self._clean_calls, [])
        self.assertEqual(hotword.phoneme_corrector.calls, [])
        self.assertEqual(app.output.outputs, [])

    def test_llm_output_is_not_cleaned(self):
        hotword = StubHotword()
        llm = FakeLLM(result="润色嗯结果")
        app = self.run_processor(
            hotword, self.make_message("嗯开会"), hot=True, llm=llm
        )

        # 仅对语音识别输入调用一次清理
        self.assertEqual(self._clean_calls, ["嗯开会"])
        self.assertEqual(llm.calls[0]["text"], "开会")
        self.assertEqual(
            self.recorded_history,
            [("task-filler", "开会"), ("task-filler", "润色嗯结果")],
        )
        self.assertEqual(self.llm_md_calls[0][0][1], "润色嗯结果")


if __name__ == "__main__":
    unittest.main()
