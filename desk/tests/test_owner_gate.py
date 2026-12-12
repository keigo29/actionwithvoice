"""持ち主の話かもしれない頼みは、外（無料枠・Gemini・検索）に出さない（2026-12-12 決定：迷ったら外へ出さない）"""
import unittest

from ray import local
from tests.test_freetier import FakeGeminiHttp, FakeHttp, hybrid


class WordsTest(unittest.TestCase):
    def test_owner_talk_is_caught(self):
        for q in ["私の睡眠どう思う？", "母の誕生日に何を贈ろう", "上司とうまくいかない", "最近眠れないんだけど",
                  "膝が痛いのはなぜ", "test@example.com って合ってる？", "090-1234-5678 はどこの番号？",
                  "確定申告ってどうやるの", "my plan for tomorrow", "転職したほうがいいかな"]:
            self.assertTrue(local.maybe_owner(q, "/nonexistent"), q)

    def test_general_questions_still_go_out(self):
        for q in ["フランスの首都は？", "Pythonのリスト内包表記とは", "こんにちは", "スクワットのフォームのコツは？",
                  "光の速さはどれくらい？", "頭痛予報アプリってどういう仕組みだっけ？"]:
            self.assertFalse(local.personal(q), q)
        for q in ["フランスの首都は？", "Pythonのリスト内包表記とは", "光の速さはどれくらい？"]:
            self.assertFalse(local.maybe_owner(q, "/nonexistent"), q)


class RouteTest(unittest.TestCase):
    def test_owner_talk_skips_free_tiers_and_gemini(self):
        http, gem = FakeHttp({"groq": [["来ません。"]]}), FakeGeminiHttp([["来ません。"]])
        h, claude = hybrid(gem, http)
        res = h.ask("母の誕生日に何を贈ろう", lambda t: None)
        self.assertEqual(res.by, "claude")
        self.assertEqual(http.calls, [])
        self.assertEqual(gem.calls if hasattr(gem, "calls") else [], [])

    def test_owner_talk_skips_search(self):
        http = FakeHttp({"groq": [["来ません。"]]})
        h, claude = hybrid(FakeGeminiHttp([["来ません。"]]), http)
        h.search = type("S", (), {"ask": lambda *a, **k: self.fail("検索に渡した")})()
        self.assertEqual(h.ask("彼女と行くレストランを探して", lambda t: None).by, "claude")
        self.assertEqual(http.calls, [])

    def test_general_question_still_uses_free_tier(self):
        http = FakeHttp({"groq": [["パリです。"]]})
        h, claude = hybrid(FakeGeminiHttp([]), http)
        self.assertEqual(h.ask("フランスの首都は？", lambda t: None).by, "groq")
        self.assertEqual(claude.calls, [])

    def test_owner_questions_are_not_sent_as_history(self):
        http = FakeHttp({"groq": [["パリです。"]]})
        h, claude = hybrid(FakeGeminiHttp([]), http)
        first = h.ask("母の誕生日に何を贈ろう", lambda t: None)
        h.history[-1] = (h.history[-1][0], h.history[-1][1], "groq")  # 外の段が答えたことにしても
        h.ask("フランスの首都は？", lambda t: None, session_id=first.session_id)
        sent = str(http.calls[0][1]["messages"])
        self.assertNotIn("母の誕生日", sent)

    def test_picked_groq_does_not_get_owner_talk(self):
        local.STYLE.chat = True
        try:
            http = FakeHttp({"groq": [["来ません。"]]})
            h, claude = hybrid(FakeGeminiHttp([]), http)
            h.pick = "groq"
            self.assertEqual(h.ask("上司とうまくいかない", lambda t: None).by, "claude")
            self.assertEqual(http.calls, [])
            self.assertIn("いつもの振り分け", h.pick_note)
        finally:
            local.STYLE.chat = False


if __name__ == "__main__":
    unittest.main()
