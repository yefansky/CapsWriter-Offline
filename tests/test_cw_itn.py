import unittest

from core.tools.chinese_itn import chinese_to_num


class TestChineseITNPointGuard(unittest.TestCase):
    def test_point_words_are_not_decimals(self):
        cases = {
            "盘点一下": "盘点一下",
            "点一下": "点一下",
            "点击": "点击",
            "重点一点": "重点一点",
            "优点一": "优点一",
            "快一点": "快一点",
            "一点点": "一点点",
            "点一点": "点一点",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(chinese_to_num(text), expected)

    def test_malformed_point_sequences_stay_unchanged(self):
        cases = {
            "点五": "点五",
            "三点点四": "三点点四",
            "百分之三点": "百分之三点",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(chinese_to_num(text), expected)

    def test_valid_decimals_percent_time_and_date_still_convert(self):
        cases = {
            "三点一四": "3.14",
            "零点一": "0.1",
            "零点零一": "0.01",
            "一点二五": "1.25",
            "负三点五": "-3.5",
            "百分之三十": "30%",
            "百分之一点五": "1.5%",
            "十二点三十分五秒": "12:30:05",
            "二零二五年十月三日": "2025年10月3日",
            "幺九二点幺六八点幺点幺": "192.168.1.1",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(chinese_to_num(text), expected)

    def test_time_with_ke_is_not_split_into_decimal(self):
        self.assertEqual(chinese_to_num("三点一刻"), "三点一刻")

    def test_full_sentence_with_mixed_expressions(self):
        text = (
            "请盘点一下库存，再点一下按钮，重点一点处理温度零点五度、"
            "三点一四、百分之三十和十二点三十分五秒，今天是二零二五年十月三日。"
        )
        expected = (
            "请盘点一下库存，再点一下按钮，重点一点处理温度0.5度、"
            "3.14、30%和12:30:05，今天是2025年10月3日。"
        )
        self.assertEqual(chinese_to_num(text), expected)

    def test_adjacent_non_numeric_point_and_decimal(self):
        cases = {
            "盘点一下三点一四": "盘点一下3.14",
            "重点一点三点一四": "重点一点3.14",
            "点一下零点五": "点一下0.5",
            "点击百分之三十": "点击30%",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(chinese_to_num(text), expected)


if __name__ == "__main__":
    unittest.main()
