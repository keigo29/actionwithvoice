"""「〇〇とは」「〇〇と〇〇の違い」は、ノートの題や作業の言葉に当たっても Groq が答える（2026-12-31 決定）"""
import tempfile
import unittest
from pathlib import Path

from ray import local, route
from tests.test_freetier import FakeGeminiHttp, FakeHttp
from tests.test_owner_gate import hybrid


class WordsTest(unittest.TestCase):
    def test_general_explanations(self):
        for q in ["kaggleとは", "Kaggleって何？", "ギットハブとは", "ギットハブとは何ですか？", "コミットって何",
                  "パイソンとアールの違いを比べて", "パイソンとアールの違いは？", "TCPとUDPの違いを教えて"]:
            self.assertTrue(route.explain_ask(q), q)

    def test_owner_work_and_pointing_talk_is_not(self):
        for q in ["私の目標って何", "今日の予定って何", "俺のKaggleのノートとは", "母の病気とは", "これって何", "さっきのエラーって何",
                  "昨日作ったファイルって何", "今月の支出と先月の支出の違いは？", "体重と気分の違いは？", "ギットハブにプッシュして",
                  "kaggleとは何かノートに書いて", "kaggleとは、あと明日どうしよう", "claude duet って何？", "レイって何",
                  "引っ越しの計画って何", "test@example.com って何", "このコードって何"]:
            self.assertFalse(route.explain_ask(q), q)


class RouteTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        (self.root / "Notes").mkdir()
        (self.root / "Notes" / "Kaggle.md").write_text("ひみつの中身", encoding="utf-8")

    def make(self, http, gem=None):
        h, claude = hybrid(gem or FakeGeminiHttp([]), http)
        h.cfg["cmd_dir"] = str(self.root)
        return h, claude

    def test_note_title_goes_to_groq_without_the_note(self):
        http = FakeHttp({"groq": [["データ分析の大会のサイトです。"]]})
        h, claude = self.make(http)
        self.assertTrue(local.maybe_owner("kaggleとは", self.root))
        self.assertEqual(h.ask("kaggleとは", lambda t: None).by, "groq")
        sent = str(http.calls[0][1]["messages"])
        self.assertNotIn("ひみつ", sent)
        self.assertIn("言葉の説明です", sent)
        self.assertEqual(claude.calls, [])

    def test_handoff_does_not_spread_to_other_outside_tiers(self):
        http = FakeHttp({"groq": [["@検索"]], "mistral": [["来ません。"]]})
        gem = FakeGeminiHttp([["来ません。"]])
        h, claude = self.make(http, gem)
        h.search = type("S", (), {"ask": lambda *a, **k: self.fail("検索に渡した"), "available": lambda s: True})()
        self.assertEqual(h.ask("kaggleとは", lambda t: None).by, "claude")
        self.assertEqual(len(http.calls), 1)

    def test_follow_up_keeps_the_talk_only_for_groq(self):
        http = FakeHttp({"groq": [["大会のサイトです。"], ["くわしく話します。"]]})
        h, claude = self.make(http)
        first = h.ask("kaggleとは", lambda t: None)
        self.assertFalse(h._share_ok("kaggleとは", first.answer, "groq"))
        h.ask("もっと詳しく", lambda t: None, session_id=first.session_id)
        self.assertIn("kaggleとは", str(http.calls[1][1]["messages"]))

    def test_other_talk_about_the_note_stays_inside(self):
        http = FakeHttp({"groq": [["来ません。"]]})
        h, claude = self.make(http)
        self.assertEqual(h.ask("kaggleの使い方はどう決めたんだっけ", lambda t: None).by, "claude")
        self.assertEqual(http.calls, [])


class SpeechTest(unittest.TestCase):
    """画面の指示だけ・改行を忘れた答えでも、中身を話す"""

    def run_(self, *pieces):
        got = []
        out = local._Sentences(got.append)
        for p in pieces:
            self.assertEqual(out.feed(p), "go")
        self.assertEqual(out.finish(), "go")
        return got, out.answer

    def test_text_scene_alone_speaks_its_body(self):
        got, answer = self.run_('@画面 text {"title":"概要","body":"大会のサイトです。学べます"}')
        self.assertEqual(answer, "大会のサイトです。 学べます。")
        self.assertTrue(got[0].startswith('@画面 text {') and got[0].endswith("\n大会のサイトです。"), got)

    def test_speech_on_the_same_line_as_the_scene(self):
        for tail in ("", "\n", "\n二つ目です。"):
            got, answer = self.run_('@画面 table {"title":"違い","rows":[]}一つ目です。' + tail)
            self.assertTrue(answer.startswith("一つ目です。"), answer)
            self.assertEqual("二つ目" in tail, "二つ目です。" in answer)
            self.assertTrue(got[0].startswith('@画面 table {"title":"違い","rows":[]}\n'), got)

    def test_extra_brace_is_not_spoken(self):
        got, answer = self.run_('@画面 table {"title":"違い"}}\n話します。')
        self.assertEqual(answer, "話します。")

    BROKEN = '@画面 table {"title":"キャラ","columns":["名前","特徴"],"rows":[["A","金持ち"],["B",強い],["C","若い]]}'

    def test_broken_scene_is_dropped_but_the_speech_is_kept(self):
        for sep in (" ", "\n", "\n\n"):
            got, answer = self.run_(self.BROKEN + sep + "どんな特徴がありますか。")
            self.assertEqual(got, ["どんな特徴がありますか。"])

    def test_broken_scene_alone_is_not_an_answer(self):
        for end in ("", "\n"):
            got = []
            out = local._Sentences(got.append)
            out.feed(self.BROKEN + end)
            self.assertEqual((out.finish(), got), ("handoff", []))

    def test_explanation_without_a_scene_gets_one(self):
        got = []
        out = local._Sentences(got.append, "Kaggle")
        out.feed("大会のサイトです。学べます。")
        out.finish()
        self.assertEqual(got, ['@画面 text {"title": "Kaggle", "body": "大会のサイトです。"}\n大会のサイトです。', "学べます。"])
        self.assertEqual(out.answer, "大会のサイトです。 学べます。")

    def test_titles(self):
        for q, want in [("kaggleとは", "kaggle"), ("トニースタークについて", "トニースターク"), ("AとBの違いは", "AとBの違い"),
                        ("明日の予定について", ""), ("私について", ""), ("やかんの作り方", "")]:
            self.assertEqual(route.explain_title(q), want, q)
        self.assertFalse(route.explain_ask("kaggleについて"))  # ノートの話かもしれない：振り分けは変えない


class LengthTest(unittest.TestCase):
    """ふだんの説明は何枚かのプレゼン、「手短に」なら短く（2026-12-31 決定）"""
    CFG = {"ui": {"enabled": True}}

    def test_brief_words(self):
        for q in ["手短に教えて", "kaggleとは？手短に", "簡単に説明して", "ひとことで言うと何", "短く教えて", "ざっくり教えて"]:
            self.assertTrue(route.brief_ask(q), q)
        for q in ["簡単に作れるケーキ", "髪を短く切りたい", "kaggleとは", "軽く運動したい"]:
            self.assertFalse(route.brief_ask(q), q)
        self.assertTrue(route.explain_ask("手短にkaggleとは"))
        self.assertEqual(route.explain_title("kaggleとは？手短に"), "kaggle")

    def sent(self, q):
        http = FakeHttp({"groq": [["答えです。"]]})
        h, _ = hybrid(FakeGeminiHttp([]), http)
        h.cfg["ui"] = {"enabled": True}
        h.free.cfg["ui"] = {"enabled": True}
        h.ask(q, lambda t: None)
        m = http.calls[0][1]["messages"]
        return m[0]["content"], m[-1]["content"]

    def test_default_is_a_presentation_without_the_short_rules(self):
        system, ask = self.sent("光が曲がる仕組みは？")
        self.assertIn(local.PRESENT_RULES, system)
        self.assertNotIn("全部で3文まで。", system)
        self.assertTrue(ask.startswith("光が曲がる仕組みは？") and ask.endswith(local.PRESENT_ASK))

    def test_brief_is_short(self):
        system, ask = self.sent("光が曲がる仕組みを手短に教えて")
        self.assertIn(local.BRIEF_RULES, system)
        self.assertIn("全部で3文まで。", system)
        self.assertEqual(ask, "光が曲がる仕組みを手短に教えて")

    def test_chat_keeps_its_own_rules(self):
        local.STYLE.chat = True
        try:
            self.assertEqual(local.length_rules(self.CFG, "光が曲がる仕組みは？"), "")
        finally:
            local.STYLE.chat = False


if __name__ == "__main__":
    unittest.main()
