# coding: utf-8
"""独立测试：SVN 已登记时基于开发语境保守修复独立 SBN。"""
import importlib.util
import sys
import types
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HOTWORD_DIR = ROOT / "core" / "client" / "hotword"
PACKAGE = "_cw_svn_context_under_test"


def _load_text_guard():
    if PACKAGE in sys.modules:
        return sys.modules[PACKAGE + ".text_guard"]
    pkg = types.ModuleType(PACKAGE)
    pkg.__path__ = [str(HOTWORD_DIR)]
    pkg.__package__ = PACKAGE
    sys.modules[PACKAGE] = pkg
    full_name = f"{PACKAGE}.text_guard"
    spec = importlib.util.spec_from_file_location(
        full_name, HOTWORD_DIR / "text_guard.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[full_name] = mod
    spec.loader.exec_module(mod)
    return mod


TEXT_GUARD = _load_text_guard()


class SbnDevContextTests(unittest.TestCase):
    def setUp(self):
        self.repair = TEXT_GUARD.repair_registered_artifacts

    def test_sbn_corrected_next_to_dev_context(self):
        terms = ("SVN",)
        cases = {
            "SBN 提交记录里面的 SBN": "SVN 提交记录里面的 SVN",
            "SBN提交记录里面的SBN": "SVN 提交记录里面的SVN",
            "SBN 提交日志已更新": "SVN 提交日志已更新",
            "准备SBN 检出代码": "准备SVN 检出代码",
            "查看SBN 更新": "查看SVN 更新",
            "版本库 SBN 冲突": "版本库 SVN 冲突",
            "提交 SBN。": "提交 SVN。",
        }
        for text, expected in cases.items():
            self.assertEqual(self.repair(text, terms)[0], expected, text)

    def test_sbn_requires_registered_svn(self):
        text = "SBN 提交记录里面的 SBN"
        for terms in ((), ("子agent",), ("sbn",)):
            self.assertEqual(self.repair(text, terms)[0], text, terms)

    def test_plain_sbn_and_identifiers_untouched(self):
        terms = ("SVN",)
        unchanged = [
            "SBN 是一种化合物",
            "SBN 报告",
            "SBN_HOME 提交",
            "SBN2 提交记录",
            "mySBN 提交",
            "SBN-API 提交",
            "SBN.py 提交",
            "SBN.example.com 提交记录",
        ]
        for text in unchanged:
            self.assertEqual(self.repair(text, terms)[0], text, text)

    def test_paths_and_urls_untouched(self):
        terms = ("SVN",)
        unchanged = [
            "D:/repo/SBN 提交记录",
            "https://example.com/SBN 提交记录",
            r"C:\svn\SBN 提交",
            "仓库路径 SBN/sub 提交记录",
        ]
        for text in unchanged:
            self.assertEqual(self.repair(text, terms)[0], text, text)

    def test_company_name_not_turned_into_svn(self):
        terms = ("SVN",)
        cases = {
            "SBN公司的提交": "SBN公司的提交",
            "SBN 公司的提交记录": "SBN 公司的提交记录",
            "提交 SBN公司": "提交 SBN公司",
            "SBN 提交记录里面的 SBN公司提交": "SVN 提交记录里面的 SBN公司提交",
        }
        for text, expected in cases.items():
            self.assertEqual(self.repair(text, terms)[0], expected, text)

    def test_no_cross_sentence_propagation(self):
        terms = ("SVN",)
        cases = {
            "SBN 提交记录。SBN 是另一句": "SVN 提交记录。SBN 是另一句",
            "SBN 提交记录，SBN 其他": "SVN 提交记录，SBN 其他",
            "SBN 提交记录！SBN": "SVN 提交记录！SBN",
        }
        for text, expected in cases.items():
            self.assertEqual(self.repair(text, terms)[0], expected, text)

    def test_existing_svn_variants_still_repaired(self):
        terms = ("SVN",)
        self.assertEqual(self.repair("用svn提交", terms)[0], "用SVN提交")
        self.assertEqual(self.repair("进行S文提交", terms)[0], "进行SVN 提交")


if __name__ == "__main__":
    unittest.main()
