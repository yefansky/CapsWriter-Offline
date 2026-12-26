# coding: utf-8
"""独立测试：中英混合登记词归一、SVN 与子agent 误识别修复。"""
import importlib.util
import logging
import sys
import types
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HOTWORD_DIR = ROOT / "core" / "client" / "hotword"
PACKAGE = "_cw_mixed_under_test"


def _load_text_guard():
    if PACKAGE in sys.modules:
        return sys.modules[PACKAGE + ".text_guard"]

    pkg = types.ModuleType(PACKAGE)
    pkg.__path__ = [str(HOTWORD_DIR)]
    pkg.__package__ = PACKAGE
    sys.modules[PACKAGE] = pkg

    for name in ("text_guard", "hot_rule"):
        full_name = f"{PACKAGE}.{name}"
        spec = importlib.util.spec_from_file_location(
            full_name, HOTWORD_DIR / f"{name}.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[PACKAGE + ".text_guard"]


TEXT_GUARD = _load_text_guard()
HOT_RULE = sys.modules[PACKAGE + ".hot_rule"]


class MixedRegisteredWordTests(unittest.TestCase):
    def setUp(self):
        self.repair = TEXT_GUARD.repair_registered_artifacts

    def test_normalizes_registered_mixed_cases_and_spaces(self):
        terms = ("子agent",)
        for text in ("子 agent", "子Agent", "子 a g e n t", "子 AGENT", "子a g e n t"):
            self.assertEqual(self.repair(text, terms)[0], "子agent", text)
        self.assertEqual(self.repair("请派子 agent 处理", terms)[0], "请派子agent 处理")

    def test_mixed_word_requires_registration(self):
        for text in ("子 agent", "子Agent", "子 a g e n t"):
            self.assertEqual(self.repair(text, ())[0], text, text)
            self.assertEqual(self.repair(text, ("子代理",))[0], text, text)

    def test_preserves_correct_words_and_avoidance_cases(self):
        terms = ("子agent", "子代理")
        unchanged = [
            "这是 agent 吗",
            "电子 agent",
            "量子 agent",
            "子代理",
            "子agent",
            "子agentX",
            "子agent2",
            "子agent_var",
            "D:/project/子 agent",
            r"C:\dir\子 agent",
            "https://example.com/子 agent",
        ]
        for text in unchanged:
            self.assertEqual(self.repair(text, terms)[0], text, text)

    def test_zi_agent_aliases_require_development_context(self):
        terms = ("子agent", "子代理")
        self.assertEqual(self.repair("派子诶劲特处理", terms)[0], "派子agent处理")
        self.assertEqual(self.repair("调用子 A 君", terms)[0], "调用子agent")
        self.assertEqual(self.repair("开子 inject", terms)[0], "开子agent")
        self.assertEqual(self.repair("请调用子 a 君", terms)[0], "请调用子agent")
        self.assertEqual(self.repair("子诶劲特", terms)[0], "子诶劲特")
        self.assertEqual(self.repair("子 A 君", terms)[0], "子 A 君")
        self.assertEqual(self.repair("子 inject", terms)[0], "子 inject")
        self.assertEqual(self.repair("派子代理", terms)[0], "派子代理")
        self.assertEqual(self.repair("这是 agent 吗", terms)[0], "这是 agent 吗")
        self.assertEqual(self.repair("电子 agent", terms)[0], "电子 agent")
        # 未登记子agent时不启用别名修复
        self.assertEqual(self.repair("派子诶劲特", ("子代理",))[0], "派子诶劲特")
        # 路径/变量中的误识名不修复
        for text in ("派 D:/a/子 A 君", "调用子inject_var"):
            self.assertEqual(self.repair(text, terms)[0], text, text)


class SvnArtifactRepairTests(unittest.TestCase):
    def setUp(self):
        self.repair = TEXT_GUARD.repair_registered_artifacts

    def test_normalizes_registered_svn_variants(self):
        terms = ("SVN",)
        for text in ("S V N", "s.v.n", "s v n", "S.V.N", "svn", "艾斯维恩", "艾斯微恩"):
            self.assertEqual(self.repair(text, terms)[0], "SVN", text)
        self.assertEqual(self.repair("使用艾斯维恩更新", terms)[0], "使用SVN 更新")
        # 连续英文 svn 变体保留原空格，不额外插入空格
        self.assertEqual(self.repair("用svn提交", terms)[0], "用SVN提交")
        self.assertEqual(self.repair("排查svn 日志", terms)[0], "排查SVN 日志")
        self.assertEqual(self.repair("用S V N提交", terms)[0], "用SVN提交")

    def test_svn_variants_require_registration(self):
        for text in ("S V N", "s.v.n", "艾斯维恩"):
            self.assertEqual(self.repair(text, ())[0], text, text)
            self.assertEqual(self.repair(text, ("子agent",))[0], text, text)

    def test_s_prefix_corrected_with_nearby_dev_context(self):
        terms = ("SVN",)
        cases = {
            "进行S文提交": "进行SVN 提交",
            "S文提交": "SVN 提交",
            "先S 端提交": "先SVN 提交",
            "S 点更新代码": "SVN 更新代码",
            "准备S 布恩检出": "准备SVN 检出",
            "S文 提交": "SVN 提交",
            "提交前先S文": "提交前先SVN",
            "查看日志并S端回滚": "查看日志并SVN 回滚",
            "版本库冲突时S文": "版本库冲突时SVN",
        }
        for text, expected in cases.items():
            self.assertEqual(self.repair(text, terms)[0], expected, text)

    def test_s_prefix_preserved_without_dev_context_or_wrong_words(self):
        terms = ("SVN",)
        unchanged = [
            "S文",
            "S 端",
            "S 点",
            "S 布恩",
            "普通S点",
            "普通S点提交",
            "S盘",
            "S文档",
            "S文件",
            "打开D:/svn/file",
            r"C:\svn\S文提交",
            "https://s.v.n.com/a",
            "SVN_HOME",
            "s_v_n",
            "XS V NY",
            "普通S点，随后提交",
        ]
        for text in unchanged:
            self.assertEqual(self.repair(text, terms)[0], text, text)

    def test_svn_english_boundaries_and_paths(self):
        terms = ("SVN",)
        for text in ("XS V NY", "aS.v.nb", "svn_dir", "A_SVN_B", r"D:\SVN", "dir/s.v.n"):
            self.assertEqual(self.repair(text, terms)[0], text, text)

    def test_existing_hot_rule_svn_rule_kept(self):
        rules = HOT_RULE.RuleCorrector()
        rule_text = (ROOT / "hot-rule.txt").read_text(encoding="utf-8")
        rules.update_rules(rule_text)
        self.assertEqual(rules.substitute("S文提交"), "SVN 提交")
        self.assertEqual(rules.substitute("进行 S文提交"), "进行 SVN 提交")


if __name__ == "__main__":
    unittest.main()
