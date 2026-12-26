# coding: utf-8
"""输出历史与 ResultProcessor 接线回归测试；仅使用临时库，不读取真实词库/日志。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from config_client import ClientConfig as Config
from core.client.output import result_processor as rp
from core.protocol import RecognitionMessage
import core.output_history as output_history


TEMP_ROOT = Path(tempfile.gettempdir())


class NullLogger:
    def info(self, *args, **kwargs):
        pass

    def debug(self, *args, **kwargs):
        pass

    def warning(self, *args, **kwargs):
        pass

    def error(self, *args, **kwargs):
        pass


class NullConsole:
    def print(self, *args, **kwargs):
        pass

    def line(self):
        pass


class StubPhonemeCorrector:
    def __init__(self, transform=None):
        self.transform = transform

    def correct(self, text, k=10):
        transformed = self.transform(text) if self.transform else text
        return SimpleNamespace(text=transformed, matches=[], similars=[])


class StubRuleCorrector:
    def __init__(self, transform=None):
        self.transform = transform

    def substitute(self, text):
        return self.transform(text) if self.transform else text


class StubHotword:
    def __init__(self, phoneme_transform=None, rule_transform=None):
        self.phoneme_corrector = StubPhonemeCorrector(phoneme_transform)
        self.rule_corrector = StubRuleCorrector(rule_transform)

    def correct_with_context(self, text):
        return self.phoneme_corrector.correct(text).text

    def observe_context(self, text):
        pass

    def get_phoneme_corrector(self):
        return self.phoneme_corrector

    def get_rule_corrector(self):
        return self.rule_corrector


class FakeState:
    def __init__(self):
        self.last_recognition_text = None
        self.last_output_text = None
        self.websocket = None

    def set_output_text(self, text):
        self.last_output_text = text

    def pop_audio_file(self, task_id):
        return None


class FakeStream:
    def __init__(self):
        self.final_results = []

    def observe_recognition_result(self, text):
        self.final_results.append(text)


class FakeOutput:
    def __init__(self, error=None, on_output=None):
        self.outputs = []
        self.error = error
        self.on_output = on_output

    async def output(self, text, paste=None):
        self.outputs.append(text)
        if self.on_output is not None:
            self.on_output(text)
        if self.error is not None:
            raise self.error


class FakeLLM:
    def __init__(self, result="", error=None):
        self.result = result
        self.error = error
        self.calls = []

    async def process_and_output(self, text, paste=None, matched_hotwords=None):
        self.calls.append(
            {"text": text, "paste": paste, "matched_hotwords": matched_hotwords}
        )
        if self.error is not None:
            raise self.error
        return SimpleNamespace(
            result=self.result,
            processed=bool(self.result),
            token_count=0,
            polish_time=0.0,
            generation_time=0.0,
            input_text=text,
            role_name="",
        )


class FakeApp:
    def __init__(self, hotword=None, output=None, llm=None):
        self.state = FakeState()
        self.hotword = hotword or StubHotword()
        self.output = output or FakeOutput()
        self.stream = FakeStream()
        self.ws = SimpleNamespace()
        self.diary = SimpleNamespace(write=lambda *args, **kwargs: None)
        self.llm = llm or SimpleNamespace()


class OutputHistoryTests(unittest.TestCase):
    def setUp(self):
        TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=str(TEMP_ROOT))
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "logs" / "output-history.sqlite3"
        self.db_patcher = patch.object(output_history, "DB_PATH", self.db_path)
        self.db_patcher.start()
        self.addCleanup(self.db_patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def test_records_newest_first_with_types_and_preserved_newlines(self):
        stamps = iter([100.0, 200.0])
        with patch.object(output_history, "time", SimpleNamespace(time=lambda: next(stamps))):
            self.assertTrue(output_history.record_output("a", "第一行\n第二行"))
            self.assertTrue(output_history.record_output("b", "纯文本"))

        items = output_history.list_outputs()
        self.assertEqual([item["id"] for item in items], ["b", "a"])
        self.assertEqual(items[0]["text"], "纯文本")
        self.assertEqual(items[1]["text"], "第一行\n第二行")
        for item in items:
            self.assertEqual(set(item.keys()), {"id", "text", "created_at"})
            self.assertIsInstance(item["id"], str)
            self.assertIsInstance(item["text"], str)
            self.assertIsInstance(item["created_at"], float)

    def test_deduplicates_by_task_id_and_updates_text(self):
        output_history.record_output("task-1", "旧文本")
        output_history.record_output("task-1", "新文本\n保留换行")
        items = output_history.list_outputs()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "task-1")
        self.assertEqual(items[0]["text"], "新文本\n保留换行")

    def test_empty_text_is_never_recorded_or_overwritten(self):
        self.assertFalse(output_history.record_output("empty", ""))
        self.assertFalse(output_history.record_output("blank", " \n\t "))
        self.assertEqual(output_history.list_outputs(), [])

        output_history.record_output("task-1", "有效内容")
        output_history.record_output("task-1", "")
        items = output_history.list_outputs()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["text"], "有效内容")

    def test_keeps_only_latest_500_entries(self):
        counter = {"value": 1000.0}

        def tick():
            counter["value"] += 1.0
            return counter["value"]

        with patch.object(output_history, "time", SimpleNamespace(time=tick)):
            for i in range(505):
                output_history.record_output(f"task-{i}", f"文本-{i}")

        items = output_history.list_outputs()
        self.assertEqual(len(items), 500)
        self.assertEqual(items[0]["id"], "task-504")
        self.assertEqual(items[-1]["id"], "task-5")
        self.assertNotIn("task-0", {item["id"] for item in items})

        limited = output_history.list_outputs(limit=3)
        self.assertEqual([item["id"] for item in limited], ["task-504", "task-503", "task-502"])
        self.assertEqual(output_history.list_outputs(limit=0), [])
        self.assertEqual(output_history.list_outputs(limit=-1), [])

    def test_clear_outputs_empties_history(self):
        output_history.record_output("task-1", "内容")
        output_history.clear_outputs()
        self.assertEqual(output_history.list_outputs(), [])
        output_history.record_output("task-2", "之后内容")
        self.assertEqual([item["id"] for item in output_history.list_outputs()], ["task-2"])

    def test_storage_failure_is_silent_and_non_blocking(self):
        blocker = self.tmp / "blocker"
        blocker.write_text("不是目录", encoding="utf-8")
        broken_path = blocker / "output-history.sqlite3"
        with patch.object(output_history, "DB_PATH", broken_path):
            self.assertFalse(output_history.record_output("task-1", "内容"))
            self.assertEqual(output_history.list_outputs(), [])
            output_history.clear_outputs()


class ResultProcessorHistoryTests(unittest.TestCase):
    def setUp(self):
        TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=str(TEMP_ROOT))
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "logs" / "output-history.sqlite3"
        patchers = [
            patch.object(output_history, "DB_PATH", self.db_path),
            patch.object(rp, "logger", NullLogger()),
            patch.object(rp, "console", NullConsole()),
            patch.object(rp, "get_active_window_info", lambda: {"process_name": "notepad.exe"}),
            patch.object(rp, "broadcast_output_udp", lambda text: None),
            patch.object(rp, "write_llm_md", lambda *args, **kwargs: None),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def make_message(self, text, task_id="task-1", is_final=True):
        return RecognitionMessage(
            task_id=task_id,
            is_final=is_final,
            duration=1.0,
            time_start=100.0,
            time_submit=100.0,
            time_complete=100.1,
            text=text,
        )

    def run_processor(self, message, hotword=None, output=None, llm=None):
        async def _run():
            app = FakeApp(hotword=hotword, output=output, llm=llm)
            processor = rp.ResultProcessor(app)
            with patch.object(Config, "hot", True), \
                 patch.object(Config, "traditional_convert", False), \
                 patch.object(Config, "llm_enabled", llm is not None), \
                 patch.object(Config, "save_audio", False), \
                 patch.object(Config, "paste", True), \
                 patch.object(Config, "paste_apps", []), \
                 patch.object(Config, "enter_apps", []), \
                 patch.object(Config, "trash_punc", ""):
                await processor._handle_message(message)
            return app

        return asyncio.run(_run())

    def test_records_rule_corrected_text_before_output_and_even_without_focus(self):
        seen_at_output = []
        output = FakeOutput(
            error=RuntimeError("用户没有可输入焦点"),
            on_output=lambda _text: seen_at_output.append(output_history.list_outputs()),
        )
        hotword = StubHotword(rule_transform=lambda text: text.replace("规则前", "规则后\n第二行"))
        self.run_processor(self.make_message("规则前内容"), hotword=hotword, output=output)

        self.assertEqual(output.outputs, ["规则后\n第二行内容"])
        # “复制/上屏前”已经可捞取
        self.assertEqual(len(seen_at_output), 1)
        self.assertEqual(seen_at_output[0][0]["text"], "规则后\n第二行内容")
        items = output_history.list_outputs()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "task-1")
        self.assertEqual(items[0]["text"], "规则后\n第二行内容")

    def test_llm_exception_keeps_base_record_and_does_not_block_processing(self):
        llm = FakeLLM(error=RuntimeError("合成 LLM 异常"))
        self.run_processor(
            self.make_message("原始\n句子"),
            hotword=StubHotword(rule_transform=lambda text: text + "\n规则后"),
            llm=llm,
        )
        items = output_history.list_outputs()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "task-1")
        self.assertEqual(items[0]["text"], "原始\n句子\n规则后")
        self.assertEqual(len(llm.calls), 1)

    def test_llm_non_empty_output_updates_same_task_id(self):
        llm = FakeLLM(result="润色结果\n第二行")
        self.run_processor(self.make_message("原始句子"), llm=llm)
        items = output_history.list_outputs()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], "task-1")
        self.assertEqual(items[0]["text"], "润色结果\n第二行")

    def test_llm_empty_output_does_not_overwrite_base_record(self):
        llm = FakeLLM(result=" \n ")
        self.run_processor(self.make_message("原始句子"), llm=llm)
        items = output_history.list_outputs()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["text"], "原始句子")

    def test_empty_or_non_final_result_is_not_recorded(self):
        self.run_processor(self.make_message(""))
        self.assertEqual(output_history.list_outputs(), [])

        self.run_processor(self.make_message("中间结果", task_id="task-2", is_final=False))
        self.assertEqual(output_history.list_outputs(), [])

    def test_history_backend_failure_does_not_block_recognized_output(self):
        output = FakeOutput()
        with patch.object(rp, "record_output", side_effect=RuntimeError("历史库故障")):
            self.run_processor(self.make_message("仍然输出"), output=output)
        self.assertEqual(output.outputs, ["仍然输出"])


if __name__ == "__main__":
    unittest.main()
