# coding: utf-8
"""独立测试：热词文件监视热加载（多文件防抖、线程退出竞态、原子替换）。"""
import importlib.util
import logging
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

from watchdog.events import FileCreatedEvent, FileModifiedEvent, FileMovedEvent


ROOT = Path(__file__).resolve().parents[1]
HOTWORD_DIR = ROOT / "core" / "client" / "hotword"
PACKAGE = "_cw_reload_under_test"
TEMP_ROOT = Path(tempfile.gettempdir())


def _load_manager_module():
    full_name = PACKAGE + ".manager"
    if full_name in sys.modules:
        return sys.modules[full_name]

    pkg = types.ModuleType(PACKAGE)
    pkg.__path__ = [str(HOTWORD_DIR)]
    pkg.__package__ = PACKAGE
    sys.modules[PACKAGE] = pkg

    logger = logging.getLogger(PACKAGE)
    logger.addHandler(logging.NullHandler())
    logger.propagate = False
    logger.setLevel(logging.CRITICAL)
    logger_mod = types.ModuleType(PACKAGE + ".logger")
    logger_mod.logger = logger
    sys.modules[PACKAGE + ".logger"] = logger_mod
    pkg.logger = logger

    # 隔离依赖：测试只验证 manager 的监视/加载调度，不加载真实热词与规则库
    hot_rule = types.ModuleType(PACKAGE + ".hot_rule")

    class RuleCorrector:
        def __init__(self):
            self.rules = ""

        def update_rules(self, content):
            self.rules = content
            return 1

    hot_rule.RuleCorrector = RuleCorrector
    sys.modules[PACKAGE + ".hot_rule"] = hot_rule

    hot_phoneme = types.ModuleType(PACKAGE + ".hot_phoneme")

    class PhonemeCorrector:
        def __init__(self, **kwargs):
            self.options = kwargs
            self.content = ""

        def update_hotwords(self, content):
            self.content = content
            return 1

    hot_phoneme.PhonemeCorrector = PhonemeCorrector
    sys.modules[PACKAGE + ".hot_phoneme"] = hot_phoneme

    # 避免导入用户配置与真实客户端状态模块
    fake_config = types.ModuleType("config_client")
    fake_config.ClientConfig = types.SimpleNamespace(hot_thresh=0.8, hot_similar=0.6)

    class _NullConsole:
        def print(self, *args, **kwargs):
            pass

    core_pkg = types.ModuleType("core")
    core_pkg.__path__ = []
    client_pkg = types.ModuleType("core.client")
    client_pkg.__path__ = []
    state_mod = types.ModuleType("core.client.state")
    state_mod.console = _NullConsole()

    injected = {
        "config_client": fake_config,
        "core": core_pkg,
        "core.client": client_pkg,
        "core.client.state": state_mod,
    }
    saved = {name: sys.modules.get(name) for name in injected}
    sys.modules.update(injected)
    try:
        spec = importlib.util.spec_from_file_location(
            full_name, HOTWORD_DIR / "manager.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = mod
        spec.loader.exec_module(mod)
    finally:
        for name, old in saved.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old

    return mod


MANAGER_MODULE = _load_manager_module()
HotwordManager = MANAGER_MODULE.HotwordManager
HotwordFileHandler = MANAGER_MODULE._HotwordFileHandler


def _wait_until(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class WatchdogReloadTests(unittest.TestCase):
    def setUp(self):
        TEMP_ROOT.mkdir(parents=True, exist_ok=True)
        self._tmp = tempfile.TemporaryDirectory(dir=str(TEMP_ROOT))
        self.tmp = Path(self._tmp.name)
        self.hot_path = self.tmp / "hot.txt"
        self.rule_path = self.tmp / "hot-rule.txt"
        self.hot_path.write_text("", encoding="utf-8")
        self.rule_path.write_text("", encoding="utf-8")
        self.rule_loads = 0

    def tearDown(self):
        self._tmp.cleanup()

    def _make_manager(self, hot_delay=None):
        manager = HotwordManager(
            hotword_files={"hot": self.hot_path, "rule": self.rule_path},
            threshold=0.7,
        )
        self.loads = {"hot": 0, "rule": 0}

        def load_hot():
            if hot_delay is not None:
                hot_delay()
            self.loads["hot"] += 1

        def load_rule():
            self.loads["rule"] += 1

        manager._load_hot = load_hot
        manager._load_rule = load_rule
        return manager

    def test_multiple_files_rapid_changes_all_reloaded(self):
        manager = self._make_manager()
        handler = HotwordFileHandler(manager)
        handler._debounce_delay = 0.1

        # 短时间内连续修改两个文件：旧实现只记最后一个事件
        handler.on_modified(FileModifiedEvent(str(self.hot_path)))
        handler.on_modified(FileModifiedEvent(str(self.rule_path)))

        self.assertTrue(_wait_until(lambda: self.loads["hot"] == 1 and self.loads["rule"] == 1))
        time.sleep(0.2)
        self.assertEqual(self.loads, {"hot": 1, "rule": 1})

    def test_event_during_reload_not_lost_on_worker_exit(self):
        started = threading.Event()
        release = threading.Event()

        def slow_load_hot():
            started.set()
            release.wait(timeout=2)

        manager = self._make_manager(hot_delay=slow_load_hot)
        handler = HotwordFileHandler(manager)
        handler._debounce_delay = 0.02

        handler.on_modified(FileModifiedEvent(str(self.hot_path)))
        self.assertTrue(started.wait(timeout=2), "热词加载未开始")

        # 在加载线程尚未退出时触发另一个文件，旧实现会丢失该事件
        handler.on_modified(FileModifiedEvent(str(self.rule_path)))
        release.set()

        self.assertTrue(
            _wait_until(lambda: self.loads["rule"] == 1 and self.loads["hot"] == 1),
            "线程退出竞态导致事件丢失",
        )

    def test_atomic_replace_moved_event_reloads_target(self):
        manager = self._make_manager()
        handler = HotwordFileHandler(manager)
        handler._debounce_delay = 0.02

        temp_path = self.tmp / "hot.txt.tmp"
        handler.on_moved(FileMovedEvent(str(temp_path), str(self.hot_path)))

        self.assertTrue(_wait_until(lambda: self.loads["hot"] == 1))
        time.sleep(0.1)
        self.assertEqual(self.loads["rule"], 0)

    def test_created_event_and_unrelated_file_ignored(self):
        manager = self._make_manager()
        handler = HotwordFileHandler(manager)
        handler._debounce_delay = 0.02

        handler.on_modified(FileModifiedEvent(str(self.tmp / "other.txt")))
        handler.on_created(FileCreatedEvent(str(self.rule_path)))

        self.assertTrue(_wait_until(lambda: self.loads["rule"] == 1))
        time.sleep(0.1)
        self.assertEqual(self.loads["hot"], 0)

    def test_real_observer_atomic_replace(self):
        manager = self._make_manager()
        manager.start_file_watcher()
        try:
            time.sleep(0.3)
            tmp_path = self.tmp / "hot.txt.tmp"
            tmp_path.write_text("新内容", encoding="utf-8")
            os.replace(tmp_path, self.hot_path)

            self.assertTrue(
                _wait_until(lambda: self.loads["hot"] >= 1, timeout=5.0),
                "真实文件监视未捕获原子替换",
            )
        finally:
            manager.stop_file_watcher()


if __name__ == "__main__":
    unittest.main()
