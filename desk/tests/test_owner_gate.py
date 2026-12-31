"""持ち主の話かもしれない頼みは、外（無料枠・Gemini・検索）に出さない（2026-12-12 決定：迷ったら外へ出さない）"""
import unittest

from ray import local
from tests.test_freetier import FakeGeminiHttp, FakeHttp
from tests.test_freetier import hybrid as _hybrid


def hybrid(gem, http, c=None):
    """学習しない段を1つも置かない（どの無料枠にも渡さないことを確かめる）"""
    h, claude = _hybrid(gem, http, c=c)
    if c is None:
        for t in h.free.c["tiers"]:
            t["no_training"] = False
    return h, claude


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


class NoTrainingTest(unittest.TestCase):
    """学習しない段（no_training）にだけは、持ち主の話（データの要らないもの）を渡す（2026-12-12）"""

    def make(self, answers):
        from tests.test_freetier import cfg
        c = cfg()
        for t in c["free"]["tiers"]:
            t["no_training"] = t["name"] == "cloudflare"
        http = FakeHttp(answers)
        h, claude = hybrid(FakeGeminiHttp([["来ません。"]]), http, c=c)
        return h, claude, http

    def test_owner_talk_goes_only_to_no_training_tier(self):
        h, claude, http = self.make({"groq": [["来ません。"]], "cloudflare": [["話してみましょう。"]]})
        res = h.ask("上司とうまくいかない", lambda t: None)
        self.assertEqual(res.by, "cloudflare")
        self.assertEqual([c[0] for c in http.calls], ["cloudflare"])
        self.assertEqual(claude.calls, [])

    def test_owner_data_goes_only_to_no_training_tier(self):
        # 2026-12-21 決定：持ち主の記録（お金・体）も、学習に使わない段には Ray が読んで渡してよい。学習に使う段には渡さない
        h, claude, http = self.make({"cloudflare": [["記録には見当たりません。"]] * 4})
        for q in ["私の今月の出費は？", "私の体重どう？"]:
            self.assertNotIn(h.ask(q, lambda t: None).by, ("groq", "gemini"), q)
        self.assertEqual({c[0] for c in http.calls} - {"cloudflare"}, set())

    def test_writes_and_lookups_still_stay_in(self):
        # 書き換えの頼み・渡す記録が無い頼みは、学習に使わない段にも回さない（Codex・Claude が Cmd で作業する）
        h, claude, http = self.make({"cloudflare": [["来ません。"]]})
        for q in ["母の電話番号 090-1234-5678 を覚えて", "彼女と行くレストランを探して"]:
            self.assertNotIn(h.ask(q, lambda t: None).by, ("cloudflare", "groq", "gemini"), q)
        self.assertEqual(http.calls, [])

    def test_no_training_tier_failure_goes_to_claude(self):
        h, claude, http = self.make({"cloudflare": [500]})
        self.assertEqual(h.ask("上司とうまくいかない", lambda t: None).by, "claude")
        self.assertEqual([c[0] for c in http.calls], ["cloudflare"])

    def test_without_no_training_tier_nothing_goes_out(self):
        http = FakeHttp({"cloudflare": [["来ません。"]]})
        h, claude = hybrid(FakeGeminiHttp([]), http)
        for t in h.free.c["tiers"]:
            t["no_training"] = False
        self.assertEqual(h.ask("上司とうまくいかない", lambda t: None).by, "claude")
        self.assertEqual(http.calls, [])

    def test_default_config_trusts_cloudflare_then_groq(self):
        from ray import config
        from ray.freetier import FreeTierBrain
        c = config.load("/nonexistent.toml")
        self.assertEqual(FreeTierBrain(c, env={}).no_training(), ["cloudflare", "groq"])

    def test_groq_is_the_backup_for_records(self):
        """Cloudflare が使えないとき、同じ記録を Groq に渡す。学習に使う段には渡さない。「記録を持っていない」の決まりは付けない"""
        from tests.test_freetier import cfg
        c = cfg()
        for t in c["free"]["tiers"]:
            t["no_training"] = t["name"] in ("cloudflare", "groq")
        gem = FakeGeminiHttp([["来ません。"]])
        for q in ("私の体重どう？", "今日の予定は？"):
            http = FakeHttp({"cloudflare": [500] * 3, "groq": [["横ばいです。"]] * 3})
            h, claude = hybrid(gem, http, c=c)
            res = h.ask(q, lambda t: None)
            names = [x[0] for x in http.calls]
            self.assertEqual(res.by, "groq", q)
            self.assertEqual(names[0], "cloudflare", q)
            self.assertLessEqual(set(names), {"cloudflare", "groq"})
            self.assertNotIn("1つも持っていない", str(http.calls[-1]))
        self.assertEqual(gem.bodies, [])

    def test_records_too_long_for_groq_are_not_sent(self):
        from tests.test_freetier import free
        http = FakeHttp({"groq": [["はい。"]] * 2})
        f = free(http)
        next(t for t in f.c["tiers"] if t["name"] == "groq")["tpm"] = 8000
        self.assertIsNone(f.ask([], "予定は？", lambda t: None, data="記録" * 5000, only=["groq"]))
        self.assertEqual((http.calls, f.tried), ([], [{"name": "groq", "result": "too_long"}]))
        self.assertEqual(f.ask([], "予定は？", lambda t: None, data="10時に会議", only=["groq"]), "はい。")
