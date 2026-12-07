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


class MoneySummaryTest(unittest.TestCase):
    def test_summary_counts_month(self):
        import json
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "Data").mkdir()
            txs = [
                {"type": "income", "amount": 200000, "date": "2026-11-10", "category": "other-in"},
                {"type": "expense", "amount": 50000, "date": "2026-11-12", "category": "other-ex", "memo": "大きい"},
                {"type": "expense", "amount": 1000, "date": "2026-11-02", "category": "food"},
                {"type": "expense", "amount": 999, "date": "2026-10-02", "category": "food"},
            ]
            (Path(d) / "Data" / "kakei.json").write_text(json.dumps({"txs": txs}), encoding="utf-8")
            s = local.money_summary(Path(d), "11月の収支報告を詳しく")
        self.assertIn("収入 200000円、支出 51000円、差し引き 149000円", s)
        self.assertIn("大きい支出 2026-11-12 50000円", s)
        self.assertNotIn("999", s)


class MoneyReportTest(unittest.TestCase):
    def test_trigger(self):
        for t in ("11月の収支報告をして", "詳しく11月の収支報告をして", "今月の家計をまとめて", "支出を教えて"):
            self.assertTrue(local.MONEY_REPORT_RE.search(t), t)
        self.assertFalse(local.MONEY_REPORT_RE.search("今日の天気を教えて"))

    def test_four_scenes_within_limits(self):
        import json
        import tempfile
        from pathlib import Path

        txs = [{"type": "income", "amount": 230868, "date": "2026-11-10", "category": "other-in"},
               {"type": "expense", "amount": 50000, "date": "2026-11-12", "category": "other-ex", "memo": "A"},
               {"type": "expense", "amount": 50000, "date": "2026-11-12", "category": "other-ex", "memo": "B"},
               {"type": "expense", "amount": 3000, "date": "2026-11-20", "category": "food"}]
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "Data").mkdir()
            (Path(d) / "Data" / "kakei.json").write_text(json.dumps({"txs": txs}), encoding="utf-8")
            scenes = local.money_scenes(Path(d), "11月の収支報告をして")
            self.assertEqual(local.money_scenes(Path(d), "10月の収支報告をして"), [])
        self.assertEqual([s[0].split()[1] for s in scenes], ["kakei", "chart", "table", "chart"])
        self.assertLessEqual(sum(len(s[1]) for s in scenes), 6)
        for line, sentences in scenes:
            json.loads(line.split(" ", 2)[2])  # 画面の指示の JSON が正しい
            self.assertTrue(all(len(s) <= 45 for s in sentences), sentences)
        self.assertIn("収入は23万868円", scenes[0][1][1])


class CodexHandoffTest(unittest.TestCase):
    def test_handoff_mark_goes_to_claude(self):
        from ray import brain
        from tests.test_codex import FakeCodex, make

        class Handoff(FakeCodex):
            def ask(self, text, on_text, **kw):
                self.calls.append({"text": text, **kw})
                return brain.Result(answer="@クロード メモから、おすすめのセットの組み方を教えてください。",
                                    by="codex", usage={"wall_ms": 1})

        h, claude, cx, _ = make(cmd=True, cx=Handoff())
        res = h.ask("今月の家計を見せて", lambda t: None)
        self.assertEqual(res.by, "claude")
        self.assertEqual(len(cx.calls), 1)
        self.assertNotIn("@クロード", res.answer)


class CodexWaitTest(unittest.TestCase):
    def test_filler_is_said_only_when_slow(self):
        import time
        from tests.test_codex import FakeCodex, make

        orig = local.CODEX_WAIT_WORDS
        local.CODEX_WAIT_WORDS = [(0.05, "まだ調べています。")]
        try:
            for delay, expect in ((0.2, True), (0.0, False)):
                h, _, cx, _ = make(cmd=True)
                real = cx.ask

                def slow(*a, _real=real, _d=delay, **k):
                    time.sleep(_d)
                    return _real(*a, **k)
                cx.ask = slow
                said = []
                h.ask("予定を追加して", said.append)
                self.assertEqual("まだ調べています。" in said, expect, delay)
        finally:
            local.CODEX_WAIT_WORDS = orig

    def test_codex_effort_defaults_to_low(self):
        from ray import config

        self.assertEqual(config.load("/nonexistent.toml")["codex"]["effort"], "low")


if __name__ == "__main__":
    unittest.main()
