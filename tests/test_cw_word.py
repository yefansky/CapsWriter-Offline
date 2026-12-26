# coding: utf-8
"""独立测试：热词完整词边界保护、登记词内保守修复、别名与规则。"""
import importlib.util
import logging
import sys
import types
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HOTWORD_DIR = ROOT / "core" / "client" / "hotword"
PACKAGE = "_cw_word_under_test"


def _load_hotword_modules():
    if PACKAGE in sys.modules:
        return sys.modules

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

    for name in [
        "algo_phoneme",
        "algo_calc",
        "rag_fast",
        "rag_fast_batch",
        "text_guard",
        "hot_phoneme",
        "hot_rule",
    ]:
        full_name = f"{PACKAGE}.{name}"
        spec = importlib.util.spec_from_file_location(
            full_name, HOTWORD_DIR / f"{name}.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = mod
        spec.loader.exec_module(mod)

    return sys.modules


MODULES = _load_hotword_modules()
TEXT_GUARD = MODULES[PACKAGE + ".text_guard"]
HOT_PHONEME = MODULES[PACKAGE + ".hot_phoneme"]
HOT_RULE = MODULES[PACKAGE + ".hot_rule"]


class RegisteredArtifactRepairTests(unittest.TestCase):
    def test_repairs_only_registered_common_words(self):
        repair = TEXT_GUARD.repair_registered_artifacts
        terms = ("代码库", "盘点一下")
        self.assertEqual(repair("盘.1", terms)[0], "盘点一下")
        self.assertEqual(repair("盘.1下", terms)[0], "盘点一下")
        self.assertEqual(repair("请先盘.1下数据", terms)[0], "请先盘点一下数据")
        self.assertEqual(repair("盘点一下", terms)[0], "盘点一下")
        # 未登记词或非前缀场景保持原样
        for text in ["硬盘.1", "文件.1", "版本.2", "盘.1下", "盘.1"]:
            self.assertEqual(
                TEXT_GUARD.repair_registered_artifacts(text, ("代码库",))[0],
                text,
                text,
            )
        for text in ["硬盘.1", "文件.1", "版本.2", "1.1", "192.168.1.1",
                     r"D:\1.1", r"C:/dir/1.1", r"C:\盘.1", "目录/盘.1", "盘.1.2"]:
            self.assertEqual(
                TEXT_GUARD.repair_registered_artifacts(text, terms)[0], text, text
            )
        self.assertEqual(
            TEXT_GUARD.repair_registered_artifacts("原始.1文本", ())[0], "原始.1文本"
        )

    def test_generalized_cuda_repair_uses_registered_library_words(self):
        repair = TEXT_GUARD.repair_registered_artifacts
        terms = (
            "代码库",
            "数据库",
            "依赖库",
            "关系数据库",
            "盘点一下",
            "数据库",  # 重复登记去重后仍按唯一候选处理
        )
        self.assertEqual(repair("代码CUDA", terms)[0], "代码库的")
        self.assertEqual(repair("更新代码CUDA索引", terms)[0], "更新代码库的索引")
        self.assertEqual(repair("代码CUDA的", terms)[0], "代码库的")
        self.assertEqual(repair("数据CUDA", terms)[0], "数据库的")
        self.assertEqual(repair("数据CUDA的索引", terms)[0], "数据库的索引")
        self.assertEqual(repair("依赖CUDA", terms)[0], "依赖库的")
        self.assertEqual(repair("依赖CUDA索引", terms)[0], "依赖库的索引")
        # 重叠前缀优先长词
        self.assertEqual(repair("关系数据CUDA", terms)[0], "关系数据库的")
        # 未登记的“……库”不得被自动修复
        for text in ["平台CUDA", "类型CUDA", "网络CUDA", "硬盘CUDA"]:
            self.assertEqual(repair(text, terms)[0], text, text)

    def test_cuda_repair_preserves_genuine_cuda_and_paths(self):
        repair = TEXT_GUARD.repair_registered_artifacts
        terms = ("代码库", "数据库", "依赖库", "盘点一下")
        for text in [
            "代码 CUDA 加速",
            "数据 CUDA 加速",
            "CUDA编程",
            "CUDA加速",
            "CUDA版本",
            "CUDA API",
            "数据CUDA编程",
            "数据CUDA加速",
            "数据CUDA版本",
            "数据CUDA kernel",
            "数据CUDAAPI",
            "数据CUDA相关英文",
            r"C:\数据CUDA",
            r"D:/数据CUDA/file",
            r"D:\代码CUDA\说明",
        ]:
            self.assertEqual(repair(text, terms)[0], text, text)

    def test_decimal_prefix_completion_requires_unique_candidate(self):
        repair = TEXT_GUARD.repair_registered_artifacts
        ambiguous = ("盘点一下", "盘点一次")
        self.assertEqual(repair("盘.1", ambiguous)[0], "盘.1")
        self.assertEqual(repair("盘.1下", ambiguous)[0], "盘点一下")
        self.assertEqual(repair("盘.1", ("盘点一下", "盘点一下"))[0], "盘点一下")


class PhonemeCorrectorBoundaryTests(unittest.TestCase):
    def make_corrector(self, hotwords, threshold=0.85, similar=0.6):
        corrector = HOT_PHONEME.PhonemeCorrector(
            threshold=threshold, similar_threshold=similar
        )
        corrector.update_hotwords(hotwords)
        return corrector

    def test_registered_words_basic(self):
        corrector = self.make_corrector("代码库\n盘点一下")
        self.assertEqual(corrector.correct("代码库的").text, "代码库的")
        self.assertEqual(corrector.correct("代码库").text, "代码库")
        self.assertEqual(corrector.correct("查看代码库的说明").text, "查看代码库的说明")
        self.assertEqual(corrector.correct("盘.1").text, "盘点一下")
        self.assertEqual(corrector.correct("盘.1下").text, "盘点一下")
        self.assertEqual(corrector.correct("盘点一下").text, "盘点一下")
        self.assertEqual(corrector.correct("请先盘.1下数据").text, "请先盘点一下数据")

    def test_legacy_cuda_fragment_repair(self):
        corrector = self.make_corrector("代码库\n盘点一下")
        self.assertEqual(corrector.correct("代码CUDA").text, "代码库的")
        self.assertEqual(
            corrector.correct("更新代码CUDA索引").text, "更新代码库的索引"
        )
        self.assertEqual(corrector.correct("代码CUDA的").text, "代码库的")

    def test_generalized_cuda_fragment_repair_for_all_library_words(self):
        corrector = self.make_corrector("代码库\n数据库\n依赖库\n盘点一下")
        self.assertEqual(corrector.correct("数据CUDA").text, "数据库的")
        self.assertEqual(corrector.correct("依赖CUDA索引").text, "依赖库的索引")
        self.assertEqual(corrector.correct("数据CUDA的").text, "数据库的")
        for text in [
            "平台CUDA",
            "数据 CUDA 加速",
            "数据CUDA编程",
            "数据CUDA加速",
            "数据CUDA版本",
            "数据CUDA API",
            r"D:/数据CUDA/file",
        ]:
            self.assertEqual(corrector.correct(text).text, text, text)

    def test_preserve_non_registered_and_genuine_cuda(self):
        corrector = self.make_corrector("代码库\n盘点一下")
        for text in [
            "硬盘.1",
            "文件.1",
            "版本.2",
            "代码 CUDA 加速",
            "CUDA编程",
            "用CUDA训练",
            "cuda",
            "普通文本没有热词",
            r"打开D:\1.1",
            r"C:/dir/文件.1",
            "版本.2.3",
        ]:
            self.assertEqual(corrector.correct(text).text, text, text)

    def test_whole_word_protection_against_alias(self):
        # 即使 CUDA 及旧别名已登记，已登记的“代码库”也不得被跨边界改为“代码CUDA”
        corrector = self.make_corrector("CUDA|库达|库的\n代码库\n盘点一下")
        self.assertEqual(corrector.correct("代码库的").text, "代码库的")
        self.assertEqual(corrector.correct("更新代码库的索引").text, "更新代码库的索引")
        self.assertEqual(corrector.correct("代码库").text, "代码库")

    def test_genuine_cuda_and_old_alias_still_work(self):
        corrector = self.make_corrector("CUDA|库达|库的")
        self.assertEqual(corrector.correct("用CUDA训练").text, "用CUDA训练")
        self.assertEqual(corrector.correct("cuda").text, "CUDA")
        self.assertEqual(corrector.correct("库达").text, "CUDA")
        self.assertEqual(corrector.correct(r"打开D:\1.1").text, r"打开D:\1.1")

    def test_existing_blacklist_is_preserved(self):
        corrector = self.make_corrector("CUDA|库达|库的 ~~~ 库的\n代码库")
        result = corrector.correct("库的")
        self.assertEqual(result.text, "库的")
        self.assertEqual(result.matches, [])
        corrector2 = self.make_corrector("CUDA ~~~ 库达")
        self.assertEqual(corrector2.correct("库达").text, "库达")

    def test_threshold_is_not_lowered_globally(self):
        corrector = HOT_PHONEME.PhonemeCorrector()
        self.assertEqual(corrector.threshold, 0.85)
        self.assertAlmostEqual(corrector.similar_threshold, 0.65)


class RuleCorrectorCompatibilityTests(unittest.TestCase):
    def test_old_rule_syntax_still_substitutes(self):
        corrector = HOT_RULE.RuleCorrector()
        count = corrector.update_rules(
            "毫安时 = mAh\n(艾特)\\s*(\\w+)\\s*(点)\\s*(\\w+) = @\\2.\\4"
        )
        self.assertEqual(count, 2)
        self.assertEqual(corrector.substitute("5000毫安时"), "5000mAh")
        self.assertEqual(corrector.substitute("艾特 user 点 example"), "@user.example")
        self.assertEqual(corrector.substitute(r"D:\1.1"), r"D:\1.1")


if __name__ == "__main__":
    unittest.main()
