# coding: utf-8
"""语气词清理纯函数测试；全部使用合成短句，不依赖真实用户数据。"""

from __future__ import annotations

import unittest

from core.client.output.fillers import clean_fillers


class CleanFillersTests(unittest.TestCase):
    """验证 clean_fillers 对常见语气词、标点和需要保留内容的处理。"""

    def assert_clean(self, text: str, expected: str) -> None:
        self.assertEqual(clean_fillers(text), expected)

    def test_single_and_consecutive_fillers_with_punctuation_become_empty(self):
        cases = (
            ("啊", ""),
            ("呃", ""),
            ("嗯", ""),
            ("啊呃嗯", ""),
            ("啊啊啊，嗯嗯。", ""),
            ("啊，呃，嗯！", ""),
            ("嗯啊，呃。", ""),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assert_clean(text, expected)

    def test_leading_filler_before_number_is_removed(self):
        self.assert_clean("呃给2个视图", "给2个视图")

    def test_fillers_between_chinese_words_are_removed(self):
        cases = (
            ("肯定啊是", "肯定是"),
            ("按照呃任务", "按照任务"),
            ("这个啊子任务", "这个子任务"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assert_clean(text, expected)

    def test_trailing_fillers_before_punctuation_keep_meaningful_punctuation(self):
        cases = (
            ("软件啊，我的", "软件，我的"),
            ("盘点一下，啊，这个点", "盘点一下，这个点"),
            ("开头啊，主agent", "开头，主agent"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assert_clean(text, expected)

    def test_quoted_text_and_backtick_content_are_preserved(self):
        cases = (
            ("他说“啊，这个”和`嗯`，啊，好的。", "他说“啊，这个”和`嗯`，好的。"),
            ('原样“啊”、"呃"、`嗯`、「呃」、『啊』。', '原样“啊”、"呃"、`嗯`、「呃」、『啊』。'),
            ("“啊”", "“啊”"),
            ("`呃`", "`呃`"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assert_clean(text, expected)

    def test_amount_and_fixed_words_containing_filler_characters_are_preserved(self):
        cases = (
            ("金额 1.2 万元", "金额 1.2 万元"),
            ("金额和额度保持不变", "金额和额度保持不变"),
            ("啊哈", "啊哈"),
            ("啊哈！", "啊哈！"),
            ("嗯哼", "嗯哼"),
            ("嗯哼，你好", "嗯哼，你好"),
            ("呃逆", "呃逆"),
            ("呃逆，需要就医", "呃逆，需要就医"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assert_clean(text, expected)

    def test_url_and_path_are_preserved(self):
        cases = (
            ("https://example.com/啊/呃/嗯?q=啊", "https://example.com/啊/呃/嗯?q=啊"),
            ("参考 https://example.com/啊/呃/嗯?q=啊 这个链接", "参考 https://example.com/啊/呃/嗯?q=啊 这个链接"),
            ("啊，看 https://example.com/啊/呃 这个地址。", "看 https://example.com/啊/呃 这个地址。"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assert_clean(text, expected)

    def test_newlines_and_punctuation_without_fillers_are_unchanged(self):
        cases = (
            ("第一行\n第二行", "第一行\n第二行"),
            ("第一行。\n第二行！", "第一行。\n第二行！"),
            ("你好，世界！这是测试。", "你好，世界！这是测试。"),
            ("第一行啊。\n第二行", "第一行。\n第二行"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                self.assert_clean(text, expected)

    def test_empty_input_stays_empty(self):
        self.assert_clean("", "")


if __name__ == "__main__":
    unittest.main()
