# coding: utf-8
"""个人词表分级纠错：使用内置虚构小词表 fixture，不读取真实词库。"""
import importlib.util
import logging
import sys
import types
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HOTWORD_DIR = ROOT / "core" / "client" / "hotword"
PACKAGE = "_cw_personal_under_test"

# 全虚构的小词表，仅覆盖分级匹配、别名、黑名单与文本保护所需的测试场景。
HOTWORD_FIXTURE = """\
# 单元测试专用虚构词表
云帆科技
青禾园
星图
星图库
资料库
清点一下
林清和
周明
云朵团团
顾知远 | 顾志远
Nebula3-ASR | 云雀ASR | 云雀3ASR
Nebula3-TTS | 云雀TTS
蓝镜鱼 | 蓝鲸鱼
布袋狸 | 布袋里
陆鸣轩 | 陆明轩
Claude Code | cloud cold
Claude | cloud
CUDA | 酷的
design | 点赞
行为树 | 行为数
子agent | 是 agent | 贼 agent | 是 A 君车
GitHub
SVN
Zephyria
Widget
demo_user
"""


def _load_modules():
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
        "personal_match",
        "hot_phoneme",
    ]:
        full_name = f"{PACKAGE}.{name}"
        spec = importlib.util.spec_from_file_location(
            full_name, HOTWORD_DIR / f"{name}.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules[full_name] = mod
        spec.loader.exec_module(mod)
    return sys.modules


MODULES = _load_modules()
PERSONAL_MATCH = MODULES[PACKAGE + ".personal_match"]
HOT_PHONEME = MODULES[PACKAGE + ".hot_phoneme"]


class PersonalMatchCorpusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.corpus = HOTWORD_FIXTURE
        cls.corrector = HOT_PHONEME.PhonemeCorrector(
            threshold=0.85, similar_threshold=0.6
        )
        cls.corrector.update_hotwords(cls.corpus)
        cls.parsed = PERSONAL_MATCH.parse_hotword_text(cls.corpus)

    def correct(self, text):
        return self.corrector.correct(text).text

    def test_all_fixture_words_are_loaded(self):
        fixture_lines = [
            line.strip()
            for line in HOTWORD_FIXTURE.splitlines()
            if line.strip() and not line.strip().startswith("#")
        ]
        self.assertEqual(len(fixture_lines), 26)
        for line in fixture_lines:
            word = line.split("|", 1)[0].strip()
            self.assertIn(word, self.corrector.hotwords, word)
        self.assertEqual(len(self.corrector.hotwords), len(self.parsed))

    def test_grading_keeps_short_names_english_out_of_chinese_fuzzy_index(self):
        matcher = self.corrector._personal
        zh_targets = [
            item.target
            for group in matcher._zh_by_key.values()
            for item in group
        ]
        self.assertTrue(zh_targets)
        self.assertTrue(all(len(word) >= 3 for word in zh_targets))
        self.assertIn("云帆科技", zh_targets)      # 四字非人名词进入中文模糊
        self.assertIn("青禾园", zh_targets)        # 三字非人名词进入中文模糊
        self.assertNotIn("星图", zh_targets)       # 两字词不模糊
        self.assertNotIn("周明", zh_targets)       # 两字人名
        self.assertNotIn("林清和", zh_targets)     # 三字人名
        self.assertNotIn("顾知远", zh_targets)     # 姓名只走字面/别名
        self.assertNotIn("GitHub", zh_targets)     # 英文不进中文模糊
        self.assertNotIn("demo_user", zh_targets)  # 英文数字不进中文模糊

    def test_chinese_full_homophone_majority_unique(self):
        self.assertEqual(self.correct("云翻科技"), "云帆科技")
        self.assertEqual(self.correct("云帆科记"), "云帆科技")
        self.assertEqual(self.correct("青和园"), "青禾园")
        # 三字尤其严格：字全同音但声调不同也不能乱换。
        self.assertEqual(self.correct("青禾院"), "青禾院")
        # 非全长同音 / 相同字不够多时保持原样。
        self.assertEqual(self.correct("云凡科技"), "云凡科技")
        self.assertEqual(self.correct("云翻科级"), "云翻科级")

    def test_two_char_and_names_never_fuzzy(self):
        self.assertEqual(self.correct("我的星图"), "我的星图")
        self.assertEqual(self.correct("星图"), "星图")
        self.assertEqual(self.correct("星途"), "星途")
        self.assertEqual(self.correct("林清和"), "林清和")
        self.assertEqual(self.correct("林清禾"), "林清禾")
        self.assertEqual(self.correct("周明"), "周明")

    def test_explicit_aliases_still_work(self):
        cases = {
            "云雀ASR": "Nebula3-ASR",
            "云雀3ASR": "Nebula3-ASR",
            "云雀TTS": "Nebula3-TTS",
            "顾志远": "顾知远",
            "顾知远": "顾知远",
            "蓝鲸鱼": "蓝镜鱼",
            "布袋里": "布袋狸",
            "陆明轩": "陆鸣轩",
            "cloud cold": "Claude Code",
            "是 agent": "子agent",
            "贼 agent": "子agent",
            "是 A 君车": "子agent",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(self.correct(source), expected)

    def test_alias_priority_over_short_protected_word_and_boundary(self):
        # agent 已是独立登记词，但更长的显式别名“是 agent”优先。
        self.assertEqual(self.correct("是 agent"), "子agent")
        # 普通中文搭配不是独立别名，不能误伤。
        self.assertEqual(self.correct("但是 agent"), "但是 agent")
        self.assertEqual(self.correct("不是 agent"), "不是 agent")

    def test_high_risk_aliases_need_local_context(self):
        # 正常点赞 / 很酷的 / 天气 cloud / 行为数据 / 真正 CUDA
        self.assertEqual(self.correct("给我点赞"), "给我点赞")
        self.assertEqual(self.correct("很酷的"), "很酷的")
        self.assertEqual(self.correct("今天天气cloud"), "今天天气cloud")
        self.assertEqual(self.correct("分析行为数据"), "分析行为数据")
        # 有明确局部语境时才触发。
        self.assertEqual(self.correct("切换点赞模式"), "切换design模式")
        self.assertEqual(self.correct("用酷的加速"), "用CUDA加速")
        self.assertEqual(self.correct("让cloud帮我写代码"), "让Claude帮我写代码")
        self.assertEqual(self.correct("用行为数节点"), "用行为树节点")

    def test_subagent_alias_requires_local_trigger_context(self):
        # 普通“是 agent”说法不替换。
        for text in ["是 agent 吗", "这是 agent 吗", "他是 agent"]:
            with self.subTest(text=text):
                self.assertEqual(self.correct(text), text)
        # 紧邻“派/调用/开/用/一个”等触发词才替换。
        cases = {
            "派是 agent": "派子agent",
            "调用是 agent": "调用子agent",
            "开是 agent": "开子agent",
            "用是 agent": "用子agent",
            "一个是 agent": "一个子agent",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                self.assertEqual(self.correct(source), expected)

    def test_english_case_and_spacing_is_boundary_safe(self):
        self.assertEqual(self.correct("git hub"), "GitHub")
        self.assertEqual(self.correct("s v n 提交"), "SVN 提交")
        self.assertEqual(self.correct("用svn提交"), "用SVN提交")
        self.assertEqual(self.correct("cuda"), "CUDA")
        self.assertEqual(self.correct("zephyria"), "zephyria")
        # 路径、URL、域名和普通英文不改。
        for text in [
            "https://github.com/repo",
            r"C:\tools\git hub",
            "/var/svn/repo",
            "git hub.com",
            "githubs",
            "svns",
            "this is a test",
            "in put the value",
            "design and model",
            "head of session",
        ]:
            self.assertEqual(self.correct(text), text, text)

    def test_english_ordinary_lowercase_not_phonetically_replaced(self):
        self.assertEqual(self.correct("zephy ria"), "zephy ria")
        self.assertEqual(self.correct("zorbix kode"), "zorbix kode")
        self.assertEqual(self.correct("my phne"), "my phne")
        self.assertEqual(self.correct("quasar soft"), "quasar soft")

    def test_text_guard_compatibility_on_fixture_corpus(self):
        self.assertEqual(self.correct("清.1下"), "清点一下")
        self.assertEqual(self.correct("星图CUDA"), "星图库的")
        self.assertEqual(self.correct("更新星图CUDA索引"), "更新星图库的索引")
        self.assertEqual(self.correct(r"打开D:\1.1"), r"打开D:\1.1")
        self.assertEqual(self.correct("资料CUDA"), "资料库的")
        self.assertEqual(self.correct("平台CUDA"), "平台CUDA")
        self.assertEqual(self.correct("星图CUDA编程"), "星图CUDA编程")


class PersonalBlacklistAndIsolationTests(unittest.TestCase):
    def make(self, hotwords):
        corrector = HOT_PHONEME.PhonemeCorrector(
            threshold=0.85, similar_threshold=0.6
        )
        corrector.update_hotwords(hotwords)
        return corrector

    def test_blacklist_is_preserved_for_aliases_and_targets(self):
        corrector = self.make("CUDA|酷的 ~~~ 酷的")
        self.assertEqual(corrector.correct("酷的").text, "酷的")
        corrector2 = self.make("CUDA ~~~ 库达")
        self.assertEqual(corrector2.correct("库达").text, "库达")

    def test_duplicate_targets_merge_aliases_instead_of_overwriting(self):
        merged = "顾知远 | 顾志远\n顾知远\n云朵团团\n云朵团团"
        parsed = PERSONAL_MATCH.parse_hotword_text(merged)
        self.assertEqual(list(parsed), ["顾知远", "云朵团团"])
        self.assertEqual(parsed["顾知远"].aliases, ("顾志远",))
        corrector = self.make(merged)
        self.assertEqual(corrector.correct("顾志远").text, "顾知远")

    def test_long_literal_target_wins_over_inner_short_alias(self):
        corrector = self.make(
            "demo_settings.py | demo_settings 点 py | demo_settings\n"
            "Guide.md | guide 点 md"
        )
        self.assertEqual(self.make(
            "demo_settings.py | demo_settings 点 py | demo_settings"
        ).correct("demo_settings.py").text, "demo_settings.py")
        self.assertEqual(corrector.correct("demo_settings 点 py").text, "demo_settings.py")
        self.assertEqual(corrector.correct("guide 点 md").text, "Guide.md")


if __name__ == "__main__":
    unittest.main()
