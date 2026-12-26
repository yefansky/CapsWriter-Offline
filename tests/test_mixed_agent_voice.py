# coding: utf-8
"""独立测试：子/主 agent 语音组合规则与 SVN 提交记录语境下的 SBN。"""
import importlib.util
import sys
import types
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
HOTWORD_DIR = ROOT / "core" / "client" / "hotword"
PACKAGE = "_cw_mixed_agent_voice_under_test"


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


class AgentVoiceRuleTests(unittest.TestCase):
    def setUp(self):
        self.repair = TEXT_GUARD.repair_registered_artifacts
        self.both = ("子agent", "主agent")

    def assert_repaired(self, cases, terms=None):
        terms = self.both if terms is None else terms
        for text, expected in cases.items():
            self.assertEqual(self.repair(text, terms)[0], expected, text)

    def assert_unchanged(self, texts, terms=None):
        terms = self.both if terms is None else terms
        for text in texts:
            self.assertEqual(self.repair(text, terms)[0], text, text)

    def test_target_registration_is_independent(self):
        self.assertEqual(self.repair("说Z一群", ("子agent",))[0], "说子agent")
        self.assertEqual(self.repair("说Z一群", ("主agent",))[0], "说Z一群")
        self.assertEqual(self.repair("分派主 agent", ("主agent",))[0], "分派主agent")
        self.assertEqual(self.repair("分派主 agent", ("子agent",))[0], "分派主 agent")
        self.assertEqual(self.repair("调用字眼群", ("子agent",))[0], "调用子agent")
        self.assertEqual(self.repair("调用主 A 君", ("子agent",))[0], "调用主 A 君")
        self.assertEqual(self.repair("调用字眼群", ("主agent",))[0], "调用字眼群")
        self.assertEqual(self.repair("调用主 A 君", ("主agent",))[0], "调用主agent")

    def test_prefix_agent_cases_and_spaces(self):
        self.assert_repaired(
            {
                "识别子 agent": "识别子agent",
                "说字 agent": "说子agent",
                "调用Z agent处理": "调用子agent处理",
                "调用字 a g e n t": "调用子agent",
                "分派主 agent": "分派主agent",
                "任务给主 Agent": "任务给主agent",
                "派工语境里子Agent": "派工语境里子agent",
            }
        )

    def test_near_phonetic_aliases_need_strong_context(self):
        self.assert_repaired(
            {
                "调用子一群处理": "调用子agent处理",
                "分派字眼群去干活": "分派子agent去干活",
                "识别主眼群": "识别主agent",
                "说Z诶劲特": "说子agent",
                "任务主 A 君": "任务主agent",
                "去干活Z一群": "去干活子agent",
                "调用子 inject": "调用子agent",
                "调用主 inject": "调用主agent",
            }
        )

    def test_short_sentence_only_for_z_yiqun_and_zi_yanqun(self):
        self.assert_repaired(
            {
                "Z一群": "子agent",
                "z一群。": "子agent。",
                " Z 一群 ": " 子agent ",
                "字眼群": "子agent",
                "字眼群！": "子agent！",
            }
        )
        self.assert_unchanged(
            [
                "子诶劲特",
                "子 A 君",
                "子 inject",
                "子一群",
                "字 agent",
                "主眼群",
            ]
        )

    def test_avoids_normal_phrases_compounds_and_paths(self):
        self.assert_unchanged(
            [
                "普通一群人",
                "Z一群人",
                "他说Z一群人去吃饭",
                "职业群",
                "主代理",
                "子代理",
                "主人",
                "电子agent",
                "量子 agent",
                "分子agent",
                "主机",
                "做安全头",
                "做眼群头",
                "做眼群头去干活",
                "D:/a/字眼群",
                "调用 D:/a/子 A 君",
                "分派 https://example.com/Z一群",
                "主 agentX",
                "调用子inject_var",
            ]
        )

    def test_trailing_head_only_consumed_before_dispatch_verb(self):
        self.assert_repaired(
            {
                "派子agent头去干活": "派子agent去干活",
                "任务主 agent头去做": "任务主agent去做",
                "调用Z一群头去做任务": "调用子agent去做任务",
                "调用字眼群头去干活": "调用子agent去干活",
                "子agent头去干活": "子agent去干活",
            }
        )
        self.assert_unchanged(
            [
                "调用子agent头",
                "调用Z一群头",
                "主agent头",
            ]
        )
        self.assertEqual(
            self.repair("调用Z一群头", ("主agent",))[0], "调用Z一群头"
        )

    def test_context_is_keyword_based_not_sentence_memory(self):
        self.assert_repaired(
            {
                "新流程里说主眼群先顶上": "新流程里说主agent先顶上",
                "把这件事交给Z一群并分派清楚": "把这件事交给子agent并分派清楚",
            }
        )


class SbnSubmitRecordTests(unittest.TestCase):
    def setUp(self):
        self.repair = TEXT_GUARD.repair_registered_artifacts

    def test_spaced_and_plain_sbn_next_to_submit_context(self):
        cases = {
            "SBN 提交记录里面的 SBN": "SVN 提交记录里面的 SVN",
            "S B N 提交记录里面的 S B N": "SVN 提交记录里面的 SVN",
            "SBN提交记录里面的SBN": "SVN 提交记录里面的SVN",
            "S B N提交记录里面的S B N": "SVN 提交记录里面的SVN",
            "S B N 提交日志已更新": "SVN 提交日志已更新",
            "准备S B N 检出代码": "准备SVN 检出代码",
            "提交 S B N。": "提交 SVN。",
        }
        for text, expected in cases.items():
            self.assertEqual(self.repair(text, ("SVN",))[0], expected, text)

    def test_sbn_requires_registered_svn(self):
        text = "S B N 提交记录里面的 S B N"
        for terms in ((), ("子agent",), ("sbn",)):
            self.assertEqual(self.repair(text, terms)[0], text, terms)

    def test_spaced_sbn_keeps_identifiers_names_and_boundaries(self):
        unchanged = [
            "S B N 是一种化合物",
            "S B N 报告",
            "S B N_HOME 提交",
            "S B N2 提交记录",
            "myS B N 提交",
            "S B N-API 提交",
            "S B N.py 提交",
            "S B N.example.com 提交记录",
            "D:/repo/S B N 提交记录",
            "https://example.com/S B N 提交记录",
            "S B N公司的提交",
            "S B N 公司的提交记录",
            "提交 S B N公司",
        ]
        for text in unchanged:
            self.assertEqual(self.repair(text, ("SVN",))[0], text, text)
        cases = {
            "S B N 提交记录。S B N 是另一句": "SVN 提交记录。S B N 是另一句",
            "S B N 提交记录，S B N 其他": "SVN 提交记录，S B N 其他",
            "S B N 提交记录里面的 S B N公司提交": "SVN 提交记录里面的 S B N公司提交",
        }
        for text, expected in cases.items():
            self.assertEqual(self.repair(text, ("SVN",))[0], expected, text)


class RegisteredRepeatCompletionTests(unittest.TestCase):
    def setUp(self):
        self.repair = TEXT_GUARD.repair_registered_artifacts

    def assert_repaired(self, cases, terms):
        for text, expected in cases.items():
            self.assertEqual(self.repair(text, terms)[0], expected, text)

    def assert_unchanged(self, texts, terms):
        for text in texts:
            self.assertEqual(self.repair(text, terms)[0], text, text)

    def test_completes_truncated_repeat_after_complete_expression(self):
        terms = ("盘点一下",)
        self.assert_repaired(
            {
                "盘点一下那个盘点，啊": "盘点一下那个盘点一下，啊",
                "盘点一下那个盘点，啊。": "盘点一下那个盘点一下，啊。",
                "盘点一下就是那个盘点。": "盘点一下就是那个盘点一下。",
                "盘点一下我说的那个盘点": "盘点一下我说的那个盘点一下",
                "盘点一下那个盘点啊": "盘点一下那个盘点一下啊",
                "盘点一下那个盘点呀，谢谢": "盘点一下那个盘点一下呀，谢谢",
            },
            terms,
        )

    def test_generalizes_to_registered_two_to_four_char_verbs(self):
        self.assert_repaired(
            {"确认一下那个确认，啊": "确认一下那个确认一下，啊"},
            ("确认一下",),
        )
        self.assert_repaired(
            {"重新盘点一下那个重新盘点，啊": "重新盘点一下那个重新盘点一下，啊"},
            ("重新盘点一下",),
        )
        self.assert_unchanged(
            ["看一下那个看，啊"],
            ("看一下",),
        )
        self.assert_unchanged(
            ["重新仔细盘点一下那个重新仔细盘点，啊"],
            ("重新仔细盘点一下",),
        )

    def test_requires_registered_one_xia_term(self):
        self.assert_unchanged(
            ["盘点一下那个盘点，啊"],
            ("盘点", "确认一下"),
        )
        self.assert_unchanged(["普通盘点", "库存盘点"], ("盘点一下",))

    def test_keeps_nonterminal_following_and_complete_one_xia(self):
        self.assert_unchanged(
            [
                "那个盘点表",
                "盘点一下那个盘点表",
                "盘点一下那个盘点结果",
                "盘点一下那个盘点一下，啊",
                "盘点一下，明天讨论",
                "盘点一下那个盘点，明天讨论",
                "盘点一下。那个盘点，啊",
                "盘点一下那个\n盘点，啊",
            ],
            ("盘点一下",),
        )

    def test_protects_paths(self):
        self.assert_unchanged(
            [
                "D:/a/盘点一下那个盘点，啊",
                "https://example.com/盘点一下那个盘点，啊",
                r"\\server\盘点一下那个盘点，啊",
            ],
            ("盘点一下",),
        )


if __name__ == "__main__":
    unittest.main()
