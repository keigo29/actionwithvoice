"""収支の質が落ちた件（2026-12-07）：お金の話の振り分けと、作り話の金額の検出"""

import unittest

from ray import local


class MoneyRoutingTest(unittest.TestCase):
    def test_money_words_go_to_claude(self):
        for t in ("11月の収支報告を詳しく", "支出の内訳は", "今月は黒字ですか", "収入はいくら"):
            self.assertTrue(local.needs_claude(t), t)
            self.assertTrue(local.is_sensitive(t), t)

    def test_report_asks_go_to_claude(self):
        for t in ("11月の趣旨報告を詳しく", "収支報告をして", "11月のまとめをお願い"):
            self.assertTrue(local.needs_claude(t), t)

    def test_general_question_stays_outside(self):
        self.assertFalse(local.needs_claude("東京タワーの高さは"))

    def test_claude_cue(self):
        for t in ("Claudeに接続し収支報告を詳しく", "クロードに聞いて", "Claudeに頼んで"):
            self.assertTrue(local.CLAUDE_CUE_RE.search(t), t)
        self.assertFalse(local.CLAUDE_CUE_RE.search("今日の天気は"))

    def test_more_words(self):
        self.assertTrue(local.MORE_RE.search("何に使ったのかなど") or local.MORE_RE.search("内訳を教えて"))
        self.assertTrue(local.MORE_RE.search("内訳を教えて"))

    def test_invented_amount(self):
        self.assertTrue(local.invented_amount("11月の様子を教えて", "収入は120万円でした。"))
        self.assertFalse(local.invented_amount("iPhoneはいくら？", "約15万円です。"))
        self.assertFalse(local.invented_amount("今日の天気は", "晴れです。"))


if __name__ == "__main__":
    unittest.main()
