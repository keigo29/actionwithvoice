"""「〇〇とは」「〇〇と〇〇の違い」は、ノートの題や作業の言葉に当たっても Groq が答える（2026-12-31 決定）"""
import io
import json
import tempfile
import unittest
import urllib.parse
from pathlib import Path

from unittest import mock

from ray import facts, local, route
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

    def test_about_a_language_goes_to_groq_but_a_note_does_not(self):
        http = FakeHttp({"groq": [["ウェブの言語です。"]]})
        h, claude = self.make(http)
        self.assertEqual(h.ask("javascriptについて教えて", lambda t: None).by, "groq")
        self.assertEqual(h.ask("kaggleについて教えて", lambda t: None).by, "claude")
        self.assertEqual(len(http.calls), 1)

    def test_how_cmd_works_reads_the_overview(self):
        for f in ("README.md", "CLAUDE.md", "Notes/はじめに.md"):
            (self.root / f).write_text("x", encoding="utf-8")
        for q in ("cmdのしくみについて教えて", "コマンドの使い方は？"):
            self.assertIn("README.md", route.ref_paths(q, self.root), q)
        self.assertNotIn("README.md", route.ref_paths("コマンドを動かして", self.root))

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

    def test_extra_bracket_does_not_swallow_the_rest(self):
        got, answer = self.run_('@画面 table {"title":"機能","columns":["名前"],"rows":[["保存"]]]}\n保存できます。\n'
                                '@画面 text {"title":"まとめ","body":"便利"}\n共同作業に向いています。')
        self.assertEqual(answer.replace("\n", "").replace(" ", ""), "保存できます。共同作業に向いています。")
        self.assertEqual([g.split("{")[0] for g in got], ["@画面 table ", "@画面 text "])

    def test_scene_split_over_lines_still_waits(self):
        got, answer = self.run_('@画面 timeline {"items":[{"time":"1年","text":"あ"}\n,{"time":"2年","text":"い"}]}\n話します。')
        self.assertEqual(answer, "話します。")
        self.assertIn("2年", got[0])

    def test_no_followed_by_a_request(self):
        from ray import deck
        self.assertEqual(deck.after_no("いいえプロジェクト減量を消しこのプランを入れて"), "プロジェクト減量を消しこのプランを入れて")
        self.assertEqual(deck.after_no("いや、明日の予定を教えて"), "明日の予定を教えて")
        for t in ("いいえ", "いいえ、大丈夫です", "いいえいらないです", "いいえ、もういいです", "大丈夫です", "はい", "いいえ、しなくていいです"):
            self.assertEqual(deck.after_no(t), "", t)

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


def wiki(pages, calls):
    """ウィキペディアの返事のまね。pages：[(題, 文)]"""
    def urlopen(req, timeout=None):
        calls.append(req)
        d = {"query": {"pages": {str(i): {"title": t, "extract": b, "index": i} for i, (t, b) in enumerate(pages, 1)}}}
        return io.BytesIO(json.dumps(d).encode())
    return urlopen


class FactsTest(unittest.TestCase):
    """名前の説明は、ウィキペディアの資料を渡して答えさせる（2026-12-31：会社の名前を作った）"""

    def setUp(self):
        facts._seen.clear()
        self.addCleanup(facts._seen.clear)

    def test_unrelated_pages_are_replaced_by_the_right_title(self):
        def urlopen(req, timeout=None):
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(req.full_url).query)
            if q["action"] == ["opensearch"]:
                return io.BytesIO(json.dumps(["x", ["チャドウィック・ボーズマン"]]).encode())
            hit = q["gsrsearch"] == ["チャドウィック・ボーズマン"]
            page = ("チャドウィック・ボーズマン", "俳優。" * 100) if hit else ("大塚芳忠", "声優。" * 100)
            return wiki([page], [])(req)
        got = facts.lookup(["チャドウィックボーズマン"], urlopen)
        self.assertIn("俳優", got)
        self.assertNotIn("声優", got)

    def test_only_unrelated_pages_means_no_facts(self):
        def urlopen(req, timeout=None):
            if "opensearch" in req.full_url:
                return io.BytesIO(b'["x", []]')
            return wiki([("大塚芳忠", "声優。")], [])(req)
        self.assertEqual(facts.lookup(["チャドウィックボーズマン"], urlopen), "")

    def test_same_name_is_asked_once(self):
        calls = []
        go = wiki([("やかん", "湯をわかす道具。" * 40)], calls)
        self.assertEqual(facts.lookup(["やかん"], go), facts.lookup(["やかん"], go))
        self.assertEqual(len(calls), 1)

    def test_without_facts_the_answer_is_short(self):
        look, sent = self.ask("トニースタークについて", found="")
        self.assertIn("この名前の資料は読めませんでした", sent)
        self.assertNotIn("プレゼンテーションの決まり", sent)

    def test_lookup_sends_only_the_name(self):
        calls = []
        got = facts.lookup(["トニースターク"], wiki([("トニー・スターク", "アイアンマンの主人公。"), ("別の人", "野球選手。")], calls))
        self.assertIn("■ トニー・スターク\nアイアンマンの主人公。", got)
        self.assertIn("野球選手", got)
        for r in calls:
            q = urllib.parse.parse_qs(urllib.parse.urlsplit(r.full_url).query)
            self.assertEqual(q["gsrsearch"], ["トニースターク"])
            self.assertEqual(r.get_header("User-agent"), "voice-assistant/1.0")

    def test_network_trouble_is_not_an_error(self):
        def down(*a, **k):
            raise OSError("つながらない")
        self.assertEqual(facts.lookup(["トニースターク"], down), "")

    def ask(self, q, notes=(), found="■ 資料の中身"):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "Notes").mkdir()
            for n in notes:
                (Path(d) / "Notes" / f"{n}.md").write_text("x", encoding="utf-8")
            http = FakeHttp({"groq": [["答えです。"]]})
            h, _ = hybrid(FakeGeminiHttp([]), http)
            h.cfg["cmd_dir"] = d
            h.cfg.setdefault("free", {})["facts"] = True
            with mock.patch.object(facts, "lookup", return_value=found) as look:
                h.ask(q, lambda t: None)
            return look, str(http.calls[0][1]["messages"]) if http.calls else ""

    def test_facts_reach_groq(self):
        look, sent = self.ask("トニースタークについて")
        look.assert_called_once_with(["トニースターク"])
        self.assertIn("■ 資料の中身", sent)
        look, _ = self.ask("トニースタークとスティーブロジャースの違いは")
        look.assert_called_once_with(["トニースターク", "スティーブロジャース"])

    def test_note_names_and_other_questions_are_not_looked_up(self):
        for q in ["kaggleとは", "kaggleについて", "私について", "フランスの首都は？", "今日はカレーを作ったよ"]:
            look, _ = self.ask(q, notes=["Kaggle"])
            look.assert_not_called()


class ShortRestTest(unittest.TestCase):
    """Groq の上限がすぐ戻るなら、その場で待って Groq に答えさせる"""

    def ask(self, wait, cut=False):
        http = FakeHttp({"groq": [(429, {"retry-after": wait}), ["戻りました。"]], "mistral": [["ミストラルです。"]]})
        h, _ = hybrid(FakeGeminiHttp([["ジェミニです。"]]), http)
        waited = []
        h.free._pause = lambda sec, c=None: waited.append(sec) or cut
        return h.ask("フランスの首都は？", lambda t: None), waited

    def test_short_rest_waits(self):
        res, waited = self.ask("4")
        self.assertEqual((res.by, res.answer), ("groq", "戻りました。"))
        self.assertTrue(0 < waited[0] <= 6)

    def test_long_rest_does_not_wait(self):
        res, waited = self.ask("20")
        self.assertEqual((res.by, waited), ("gemini", []))


if __name__ == "__main__":
    unittest.main()
