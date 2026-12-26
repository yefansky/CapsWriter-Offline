# coding: utf-8
"""上下文排序器接线集成测试：仅使用临时路径与合成日志，不读取真实词库/日志。"""

import asyncio
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from config_client import ClientConfig as Config
from core.client.output import result_processor as rp
from core.protocol import RecognitionMessage

import core.client.hotword.manager as manager_module
from core.client.hotword.manager import (
    HotwordManager,
    extract_main_terms,
    read_recent_model_outputs,
)


ROOT = Path(__file__).resolve().parents[1]
TEMP_ROOT = Path(tempfile.gettempdir())
FAKE_RANKER_MODULE = "core.client.hotword.context_rank"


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
    def __init__(self, transform=None, similars=None):
        self.transform = transform
        self.similars = list(similars or [])
        self.content = ""
        self.calls = []

    def update_hotwords(self, content):
        self.content = content
        return len(extract_main_terms(content))

    def correct(self, text, k=10):
        self.calls.append(text)
        transformed = self.transform(text) if self.transform else text
        return SimpleNamespace(text=transformed, matches=[], similars=list(self.similars))


class RecordingRanker:
    instances = []
    correct_hook = None
    observe_hook = None

    def __init__(self, terms):
        self.terms = list(terms)
        self.correct_calls = []
        self.observe_calls = []
        type(self).instances.append(self)

    def correct(self, text):
        self.correct_calls.append(text)
        hook = type(self).correct_hook
        if hook is not None:
            return hook(text)
        return text

    def observe(self, text):
        self.observe_calls.append(text)
        hook = type(self).observe_hook
        if hook is not None:
            hook(text)


class RankerHarnessMixin:
    def install_fake_ranker(self, ranker_class=RecordingRanker):
        ranker_class.instances = []
        ranker_class.correct_hook = None
        ranker_class.observe_hook = None
        fake_mod = types.ModuleType(FAKE_RANKER_MODULE)

        def factory(terms):
            return ranker_class(terms)

        fake_mod.ContextRanker = factory
        patcher = patch.dict(sys.modules, {FAKE_RANKER_MODULE: fake_mod})
        patcher.start()
        self.addCleanup(patcher.stop)
        return ranker_class

    def wait_thread(self, thread, timeout=3.0):
        if thread is None:
            return
        thread.join(timeout=timeout)
        self.assertFalse(thread.is_alive(), "上下文历史线程未结束")


class ManagerContextTests(RankerHarnessMixin, unittest.TestCase):
    def setUp(self):
        TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=str(TEMP_ROOT))
        self.tmp = Path(self._tmp.name)
        self.hot_path = self.tmp / "hot.txt"
        self.rule_path = self.tmp / "hot-rule.txt"
        self.log_path = self.tmp / "server_latest.log"
        self.hot_path.write_text("", encoding="utf-8")
        self.rule_path.write_text("", encoding="utf-8")
        logger_patcher = patch.object(manager_module, "logger", NullLogger())
        logger_patcher.start()
        self.addCleanup(logger_patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def make_manager(self):
        manager = HotwordManager(
            hotword_files={"hot": self.hot_path, "rule": self.rule_path},
            threshold=0.7,
        )
        manager.phoneme_corrector = StubPhonemeCorrector()
        manager._is_production_hot = lambda: False
        manager._get_server_log_path = lambda: self.log_path
        return manager

    def test_extracts_main_terms_only(self):
        terms = extract_main_terms(
            "\ufeff# 注释\n"
            "主词甲 | 别名一 | 别名二 ~~~ 黑词\n"
            "\n"
            "主词乙\n"
            "主词甲 | 重复别名\n"
        )
        self.assertEqual(terms, ["主词甲", "主词乙"])

    def test_ranker_built_from_main_terms_and_production_history_replayed(self):
        self.hot_path.write_text(
            "# 注释\n"
            "主词甲 | 别名一 ~~~ 黑词\n"
            "主词乙\n",
            encoding="utf-8",
        )
        self.log_path.write_text(
            "12:00:00.000 INFO  [         pipeline.py:94 ] 模型输出：第一条原始输出\n"
            "12:00:01.000 INFO  [      client.py:1  ] 热词替换后：已被纠错的结果\n"
            "12:00:02.000 INFO  [         pipeline.py:94 ] 模型输出：第二条原始输出\n"
            "12:00:03.000 INFO  [         pipeline.py:94 ] 模型输出：\n"
            "12:00:04.000 INFO  [       result.py:1  ] 收到最终识别结果: 另一条结果\n",
            encoding="utf-8",
        )
        ranker_cls = self.install_fake_ranker()
        manager = self.make_manager()
        manager._is_production_hot = lambda: True

        manager._load_hot()
        self.wait_thread(manager._history_thread)

        self.assertEqual(len(ranker_cls.instances), 1)
        ranker = ranker_cls.instances[0]
        self.assertEqual(ranker.terms, ["主词甲", "主词乙"])
        self.assertEqual(
            ranker.observe_calls,
            ["第一条原始输出", "第二条原始输出"],
        )

    def test_temp_hot_path_does_not_replay_history(self):
        self.hot_path.write_text("临时词\n", encoding="utf-8")
        self.log_path.write_text(
            "12:00:00.000 INFO  [pipeline.py:94] 模型输出：不应被读取的合成输出\n",
            encoding="utf-8",
        )
        ranker_cls = self.install_fake_ranker()
        manager = self.make_manager()
        # 即使日志路径存在，临时热词路径也不得触发历史回放
        manager._load_hot()
        self.assertIsNone(manager._history_thread)
        self.assertEqual(ranker_cls.instances[0].observe_calls, [])

    def test_log_tail_limit_and_recent_count_cap(self):
        line = ("11:11:11.111 INFO  [pipeline.py:94 ] " + "填充内容" * 40 + "\n").encode("utf-8")
        filler_count = (2 * 1024 * 1024 // len(line)) + 20
        with open(self.log_path, "wb") as handle:
            handle.write("11:11:11.000 INFO  [pipeline.py:94 ] 模型输出：太旧输出\n".encode("utf-8"))
            handle.write(line * filler_count)
            handle.write(b"")
            for index in range(1250):
                handle.write(
                    f"12:00:00.000 INFO  [pipeline.py:94 ] 模型输出：最近输出{index}\n".encode("utf-8")
                )
        self.assertGreater(self.log_path.stat().st_size, 2 * 1024 * 1024)

        ranker_cls = self.install_fake_ranker()
        manager = self.make_manager()
        manager._is_production_hot = lambda: True
        manager._load_hot()
        self.wait_thread(manager._history_thread)

        observed = ranker_cls.instances[0].observe_calls
        self.assertEqual(len(observed), 1200)
        self.assertEqual(observed[0], "最近输出50")
        self.assertEqual(observed[-1], "最近输出1249")
        self.assertNotIn("太旧输出", observed)

    def test_reload_replaces_ranker_and_old_history_stops(self):
        self.hot_path.write_text("旧词\n", encoding="utf-8")
        self.log_path.write_text(
            "\n".join(
                f"12:00:0{i}.000 INFO  [pipeline.py:94 ] 模型输出：历史{i}"
                for i in range(3)
            ),
            encoding="utf-8",
        )

        class SlowFirstRanker(RecordingRanker):
            release = threading.Event()
            started = threading.Event()

            def observe(self, text):
                super().observe(text)
                if len(type(self).instances) == 1 and not type(self).started.is_set():
                    type(self).started.set()
                    type(self).release.wait(timeout=3)

        ranker_cls = self.install_fake_ranker(SlowFirstRanker)
        manager = self.make_manager()
        manager._is_production_hot = lambda: True
        manager._load_hot()
        first_thread = manager._history_thread
        self.assertTrue(ranker_cls.started.wait(timeout=3), "旧历史线程未开始")

        self.hot_path.write_text("新词\n", encoding="utf-8")
        manager._load_hot()
        second_thread = manager._history_thread
        self.wait_thread(second_thread)

        first_ranker, second_ranker = ranker_cls.instances
        self.assertIs(manager.get_context_ranker(), second_ranker)
        self.assertEqual(second_ranker.terms, ["新词"])
        self.assertEqual(second_ranker.observe_calls, ["历史0", "历史1", "历史2"])

        ranker_cls.release.set()
        self.wait_thread(first_thread)
        time.sleep(0.05)
        # 旧线程解阻后必须在代际校验处退出，不能继续写入任何实例
        self.assertEqual(first_ranker.observe_calls, ["历史0"])
        self.assertIs(manager.get_context_ranker(), second_ranker)

    def test_ranker_exception_and_missing_ranker_fallback(self):
        self.hot_path.write_text("主词\n", encoding="utf-8")

        def broken_correct(text):
            raise RuntimeError("合成错误")

        def broken_observe(text):
            raise RuntimeError("合成错误")

        ranker_cls = self.install_fake_ranker()
        ranker_cls.correct_hook = broken_correct
        ranker_cls.observe_hook = broken_observe
        manager = self.make_manager()
        manager._load_hot()

        self.assertEqual(manager.correct_with_context("原始文本"), "原始文本")
        manager.observe_context("原始文本")  # 不抛出异常
        self.assertEqual(ranker_cls.instances[0].correct_calls, ["原始文本"])
        self.assertEqual(ranker_cls.instances[0].observe_calls, ["原始文本"])

        manager._create_context_ranker = lambda terms: (_ for _ in ()).throw(ImportError())
        manager._load_hot()
        self.assertIsNone(manager.get_context_ranker())
        self.assertEqual(manager.correct_with_context("原始文本"), "原始文本")
        manager.observe_context("原始文本")

    def test_empty_text_never_invokes_ranker(self):
        self.hot_path.write_text("主词\n", encoding="utf-8")
        ranker_cls = self.install_fake_ranker()
        ranker_cls.correct_hook = lambda text: "插入词"
        manager = self.make_manager()
        manager._load_hot()

        self.assertEqual(manager.correct_with_context(""), "")
        self.assertEqual(manager.correct_with_context("   "), "   ")
        manager.observe_context("")
        manager.observe_context("   ")
        ranker = ranker_cls.instances[0]
        self.assertEqual(ranker.correct_calls, [])
        self.assertEqual(ranker.observe_calls, [])
        self.assertEqual(manager.correct_with_context("有效文本"), "插入词")

    def test_missing_or_unreadable_log_is_safe(self):
        self.hot_path.write_text("主词\n", encoding="utf-8")
        ranker_cls = self.install_fake_ranker()
        manager = self.make_manager()
        manager._is_production_hot = lambda: True
        manager._get_server_log_path = lambda: self.tmp / "missing.log"
        manager._load_hot()
        self.wait_thread(manager._history_thread)
        self.assertEqual(ranker_cls.instances[0].observe_calls, [])
        self.assertEqual(read_recent_model_outputs(self.tmp / "missing.log"), [])


class FakeOutput:
    def __init__(self):
        self.outputs = []

    async def output(self, text, paste=None):
        self.outputs.append(text)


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


class FakeLLM:
    def __init__(self):
        self.calls = []

    async def process_and_output(self, text, paste=None, matched_hotwords=None):
        self.calls.append(
            {"text": text, "paste": paste, "matched_hotwords": matched_hotwords}
        )
        return SimpleNamespace(processed=False, result="", input_text=text, role_name="")


class FakeApp:
    def __init__(self, hotword):
        self.state = FakeState()
        self.hotword = hotword
        self.output = FakeOutput()
        self.stream = FakeStream()
        self.ws = SimpleNamespace()
        self.diary = SimpleNamespace(write=lambda *args, **kwargs: None)
        self.llm = SimpleNamespace()


class ProcessorContextTests(RankerHarnessMixin, unittest.TestCase):
    def setUp(self):
        TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=str(TEMP_ROOT))
        self.tmp = Path(self._tmp.name)
        self.hot_path = self.tmp / "hot.txt"
        self.rule_path = self.tmp / "hot-rule.txt"
        self.hot_path.write_text("主词\n", encoding="utf-8")
        self.rule_path.write_text("", encoding="utf-8")

        for patcher in [
            patch.object(manager_module, "logger", NullLogger()),
            patch.object(rp, "logger", NullLogger()),
            patch.object(rp, "console", NullConsole()),
            patch.object(rp, "get_active_window_info", lambda: {"process_name": "notepad.exe"}),
            patch.object(rp, "broadcast_output_udp", lambda text: None),
        ]:
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        self._tmp.cleanup()

    def make_manager(self, phoneme_transform=None, similars=None):
        manager = HotwordManager(
            hotword_files={"hot": self.hot_path, "rule": self.rule_path},
            threshold=0.7,
        )
        manager.phoneme_corrector = StubPhonemeCorrector(
            transform=phoneme_transform, similars=similars
        )
        manager._is_production_hot = lambda: False
        manager._get_server_log_path = lambda: self.tmp / "server_latest.log"
        manager._load_hot()
        return manager

    def make_message(self, text, is_final=True):
        return RecognitionMessage(
            task_id="task-1",
            is_final=is_final,
            duration=1.0,
            time_start=time.time(),
            time_submit=time.time(),
            time_complete=time.time() + 0.1,
            text=text,
        )

    def run_processor(self, manager, message, hot=True, llm=None):
        async def _run():
            app = FakeApp(manager)
            if llm is not None:
                app.llm = llm
            processor = rp.ResultProcessor(app)
            with patch.object(Config, "hot", hot), \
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

    def test_context_correct_before_phoneme_and_observe_raw_text(self):
        ranker_cls = self.install_fake_ranker()
        ranker_cls.correct_hook = lambda text: text.replace("原始", "上下文")
        manager = self.make_manager(phoneme_transform=lambda text: text.replace("上下文", "上下文普通"))
        app = self.run_processor(manager, self.make_message("原始句子"), hot=True)

        ranker = ranker_cls.instances[0]
        self.assertEqual(ranker.correct_calls, ["原始句子"])
        self.assertEqual(ranker.observe_calls, ["原始句子"])
        self.assertEqual(manager.phoneme_corrector.calls, ["上下文句子"])
        self.assertEqual(app.output.outputs, ["上下文普通句子"])
        self.assertEqual(app.state.last_output_text, "上下文普通句子")

    def test_hot_disabled_skips_context_ranker(self):
        ranker_cls = self.install_fake_ranker()
        ranker_cls.correct_hook = lambda text: "上下文不应出现"
        manager = self.make_manager(phoneme_transform=lambda text: "普通纠错不应应用")
        app = self.run_processor(manager, self.make_message("原始句子"), hot=False)

        ranker = ranker_cls.instances[0]
        self.assertEqual(ranker.correct_calls, [])
        self.assertEqual(ranker.observe_calls, [])
        self.assertEqual(app.output.outputs, ["原始句子"])

    def test_non_final_result_does_not_call_ranker(self):
        ranker_cls = self.install_fake_ranker()
        manager = self.make_manager()
        app = self.run_processor(manager, self.make_message("原始句子", is_final=False), hot=True)

        ranker = ranker_cls.instances[0]
        self.assertEqual(ranker.correct_calls, [])
        self.assertEqual(ranker.observe_calls, [])
        self.assertEqual(manager.phoneme_corrector.calls, [])
        self.assertEqual(app.output.outputs, [])

    def test_empty_final_result_never_inserts_words(self):
        ranker_cls = self.install_fake_ranker()
        ranker_cls.correct_hook = lambda text: "空串插词"
        manager = self.make_manager()
        app = self.run_processor(manager, self.make_message(""), hot=True)

        ranker = ranker_cls.instances[0]
        self.assertEqual(ranker.correct_calls, [])
        self.assertEqual(ranker.observe_calls, [])
        # 空识别属于无文本结果，严格禁止任何输出调用（包括空字符串），
        # 否则会触发剪贴板保存/粘贴并清空用户原有剪贴板内容。
        self.assertEqual(app.output.outputs, [])

    def test_ranker_exception_keeps_original_chain_working(self):
        ranker_cls = self.install_fake_ranker()
        ranker_cls.correct_hook = lambda text: (_ for _ in ()).throw(RuntimeError("合成错误"))
        ranker_cls.observe_hook = lambda text: (_ for _ in ()).throw(RuntimeError("合成错误"))
        manager = self.make_manager(phoneme_transform=lambda text: text.replace("原始", "普通"))
        app = self.run_processor(manager, self.make_message("原始句子"), hot=True)

        ranker = ranker_cls.instances[0]
        self.assertEqual(ranker.correct_calls, ["原始句子"])
        self.assertEqual(ranker.observe_calls, ["原始句子"])
        self.assertEqual(manager.phoneme_corrector.calls, ["原始句子"])
        self.assertEqual(app.output.outputs, ["普通句子"])

    def test_llm_called_without_hotword_candidates(self):
        self.install_fake_ranker()
        candidates = [("原词", "候选词", 0.65)]
        manager = self.make_manager(
            phoneme_transform=lambda text: text.replace("原始", "普通"),
            similars=candidates,
        )
        llm = FakeLLM()
        app = self.run_processor(
            manager, self.make_message("原始句子"), hot=True, llm=llm
        )

        # 用户主动润色（LLM 链路）仍然被调用
        self.assertEqual(len(llm.calls), 1)
        call = llm.calls[0]
        self.assertEqual(call["text"], "普通句子")
        self.assertIsNone(call["matched_hotwords"])
        self.assertNotIn("候选词", repr(call))
        self.assertEqual(app.output.outputs, [])


if __name__ == "__main__":
    unittest.main()
