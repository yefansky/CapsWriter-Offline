import threading
import time
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch
from core import output_history as history
from cw_polish import polish
from core.polish_learning import LocalLearner


class PolishBoundaryTest(unittest.TestCase):
    def test_positive(self):
        cases = {
            "先先检查配置": "先检查配置",
            "我们想我们其实想确认": "我们其实想确认",
            "插插件": "插件",
            "显显卡": "显卡",
            "文文件": "文件",
            "窗窗口": "窗口",
            "规划路规划路径": "规划路径",
            "没有办没有办法": "没有办法",
            "日志日志": "日志",
            "接口接口": "接口",
            "给给给点建议": "给点建议",
        }
        for src, want in cases.items():
            with self.subTest(src=src):
                self.assertEqual(polish(src), want)

    def test_protected(self):
        cases = [
            "echo 日志日志",
            "/tmp/日志日志",
            "https://example.com/日志日志",
            "`日志日志`",
            '"日志日志"',
            "不要不要",
            "如果如果",
            "1. 日志日志 2. 文文件",
            "服务服务端",
            "地图图像",
            "提提意见",
            "设计设计",
            "重新新建",
            "优先先看这里",
            "我想我不想提交",
            "我要他就是要",
            "空中中转",
            "一一对应",
            "文件文件夹",
            "前端端口",
            "好好好继续",
            "输出出来",
            "非常非常重要",
            "不要不要删除",
            "分析记录，更新规则，分析记录，更新规则",
            "git checkout 日志日志",
            "def 文文件():",
            "把“给给给点建议”复制过来",
        ]
        for src in cases:
            with self.subTest(src=src):
                self.assertEqual(polish(src), src)

    def test_deletion_and_long(self):
        src = (
            "显显卡 文文件 窗窗口 规划路规划路径 没有办没有办法 日志日志 接口接口 给给给点建议"
        )
        out = polish(src)
        self.assertLessEqual(len(out), len(src))
        it = iter(src)
        self.assertTrue(all(ch in it for ch in out))
        long_text = "显显卡" * 4000
        self.assertEqual(polish(long_text), long_text)


class LocalLearnerBoundaryTest(unittest.TestCase):
    def wait_done(self, obj):
        deadline = time.monotonic() + 2
        while obj._busy and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertFalse(obj._busy)

    def test_epoch_invalidates_across_instances(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(history, "DB_PATH", Path(tmp) / "历史.db"),
        ):
            for i in "甲乙丙":
                self.assertTrue(history.record_output(i, i + "锚栈"))
            obj = LocalLearner()
            obj.request()
            self.wait_done(obj)
            self.assertEqual(polish("锚锚栈"), "锚锚栈")
            self.assertEqual(polish("锚锚栈", obj.snapshot()), "锚栈")
            history.clear_outputs()
            self.assertEqual(obj.snapshot(), {})
            obj.request()
            self.wait_done(obj)
            self.assertEqual(obj.snapshot(), {})

    def test_learning_limits(self):
        self.assertEqual(LocalLearner._compute([{"text": "锚栈"}] * 10), {})
        self.assertEqual(LocalLearner._compute([{"text": x + "=锚栈"} for x in "甲乙丙"]), {})
        now = [0]
        calls = []
        obj = LocalLearner(reader=lambda: calls.append(1), clock=lambda: now[0])
        obj.request()
        self.wait_done(obj)
        for _ in range(199):
            obj.request()
        self.assertEqual(len(calls), 1)
        obj.request()
        self.wait_done(obj)
        now[0] = 1800
        obj.request()
        self.wait_done(obj)
        self.assertEqual(len(calls), 3)

    def make(self, reader):
        return LocalLearner(reader=reader, clock=lambda: 0.0)

    def test_non_blocking_and_limit(self):
        gate, started, calls = threading.Event(), threading.Event(), []

        def reader(limit=500):
            calls.append(limit)
            started.set()
            gate.wait(2)
            return [{"text": "hello"}]

        learner = self.make(reader)
        t = threading.Thread(target=learner.request)
        t.start()
        self.assertTrue(started.wait(0.5))
        t.join(0.2)
        blocked = t.is_alive()
        gate.set()
        t.join(1)
        self.assertFalse(blocked)
        self.assertEqual(calls, [500])
        self.assertIsInstance(learner.snapshot(), dict)

    def test_overlap_reads_once(self):
        gate, started, calls = threading.Event(), threading.Event(), []

        def reader(limit=500):
            calls.append(limit)
            started.set()
            gate.wait(2)
            return [{"text": "overlap"}]

        learner = self.make(reader)
        learner.request()
        self.assertTrue(started.wait(0.5))
        learner.request()
        self.assertEqual(calls, [500])
        gate.set()
        self.wait_done(learner)
        self.assertIsInstance(learner.snapshot(), dict)

    def test_clear_prevents_stale_write(self):
        gate, started = threading.Event(), threading.Event()

        def reader(limit=500):
            started.set()
            gate.wait(2)
            return [{"text": w + "边界"} for w in "甲乙丙"]

        learner = self.make(reader)
        learner.request()
        self.assertTrue(started.wait(0.5))
        learner.clear()
        gate.set()
        self.wait_done(learner)
        self.assertNotIn("边界", repr(learner.snapshot()))


if __name__ == "__main__":
    unittest.main()
