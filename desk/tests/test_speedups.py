"""応答を速くする直し（2026-12-21）：雑談の振り分け・雑音の聞き取り・録音の終わり・Codex の指示・調べものを裏で"""

import threading
import time
import unittest

from ray import codex, local, stt
from ray.app import Assistant
from ray.audio import SilenceDetector
from ray.ui import StateHub
from tests.test_ray import FakeSpeaker
from tests.test_search import RAMEN, Base, FakeNet

PROMPT = "クロード、クロードコード、レイ、ジェミニ、ソースコード、コミット、プッシュ、筋トレ、家計"


class ChatRouteTest(unittest.TestCase):
    def test_good_morning_inside_small_talk_is_not_work(self):
        self.assertFalse(local.needs_claude("お、起きたじゃん。おはようれ。"))
        # 「おはよう」だけは、これまでどおり朝のまとめ（画面つき）
        self.assertTrue(local.needs_claude("おはよう"))
        self.assertTrue(local.needs_claude("おはようございます。"))
        self.assertTrue(local.needs_claude("朝のまとめ"))


class SttTest(unittest.TestCase):
    def test_hint_words_in_a_row_are_an_echo(self):
        s = "ファンスコード、コミット、プッシュ、筋トレ、家計、横浜、東神奈川、桜木町。"
        self.assertTrue(stt.echoes_prompt(s, PROMPT))
        self.assertTrue(stt.echoes_prompt("お希望クロードを使ってレイジェミニ、ソースコード、プッシュ、筋トレ、家計、金メモ", PROMPT))

    def test_real_requests_with_hint_words_are_kept(self):
        for s in ["クロードでコミットしてプッシュして", "今日の筋トレのログは?", "家計を見せて", "レイ"]:
            self.assertFalse(stt.echoes_prompt(s, PROMPT), s)

    def test_repeated_digit_is_a_number_but_words_are_noise(self):
        self.assertEqual(stt.lone_number("4、4、4、4、4、4、"), "4")   # 2026-12-30：気分の答えが捨てられた
        for t in ("クロード、クロード、クロード、", "4、5、4、5、", "44", "", "笑笑笑"):
            self.assertEqual(stt.lone_number(t), "", t)

    def test_unsure_only_when_every_segment_is_bad(self):
        bad = {"avg_logprob": -1.4, "no_speech_prob": 0.2, "compression_ratio": 1.1}
        noise = {"avg_logprob": -0.7, "no_speech_prob": 0.9, "compression_ratio": 1.0}
        good = {"avg_logprob": -0.3, "no_speech_prob": 0.1, "compression_ratio": 1.2}
        self.assertTrue(stt.unsure([bad], {}))
        self.assertTrue(stt.unsure([bad, noise], {}))
        self.assertFalse(stt.unsure([bad, good], {}))
        self.assertFalse(stt.unsure([], {}))
        self.assertFalse(stt.unsure([{"avg_logprob": -1.07, "compression_ratio": 0.8}], {}))  # 短い「OKで」は残す
        self.assertTrue(stt.unsure([{"avg_logprob": -0.06, "compression_ratio": 3.1}], {}))  # 「お気に入り、お気に入り、…」
        self.assertFalse(stt.unsure([bad], {"drop_unsure": False}))  # 呼び名の確かめでは捨てない


class LogFixTest(unittest.TestCase):
    """2026-12-21 夜のログから：家計ラーメン・「近く」の要約・知らせの言い方"""

    def test_ramen_is_not_household_budget(self):
        self.assertEqual(stt.clean_transcript("近くの家計ラーメンを調べ"), "近くの家系ラーメンを調べ")
        self.assertEqual(stt.clean_transcript("今月の家計を見せて"), "今月の家計を見せて")

    def test_report_wording(self):
        from ray.app import report_topic
        self.assertEqual(report_topic("近くの家系ラーメンを調べて"), "近くの家系ラーメン")
        a = Assistant.__new__(Assistant)
        notes = []
        a.notify = lambda text, title="", source="ray", cue="ask": notes.append(text)
        a.report("近くの家系ラーメンを調べて", "", "調べた範囲では分かりませんでした。", "gemini")
        self.assertEqual(notes[0], "近くの家系ラーメンは、調べた範囲では分かりませんでした。")
        # 添え書き（公式では確かめられなかった）があっても、中身があれば「調べがつきました」
        a.report("家系ラーメン", "", "吉村家は横浜市にあります。公式のページでは確かめられませんでした。", "gemini")
        self.assertTrue(notes[1].startswith("家系ラーメンについて、見つけました。"))
        self.assertEqual(report_topic("えっと、何質問しようとしたか忘れた家系ラーメンの場所調べて"), "さっきの調べもの")
        a.report("近くの家系ラーメンを調べて", "", "吉村家があります。", "gemini")
        self.assertTrue(notes[2].startswith("近くの家系ラーメンについて、見つけました。"))


class NearSummaryTest(Base):
    def test_summary_is_told_where_near_is(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["横浜駅の吉村家があります。"]])
        h, _ = self.hybrid(net)
        seen = []
        orig = h.gemini.summarize
        h.gemini.summarize = lambda system, history, text, on_text: (seen.append(text), orig(system, history, text, on_text))[1]
        h.search.ask("近くの家系ラーメン教えて", [], lambda t: None)
        self.assertIn("「近く」は", seen[0])
        self.assertIn(h.search.near(), seen[0])


class NoisyRoomTest(unittest.TestCase):
    def test_steady_room_noise_counts_as_quiet(self):
        # 部屋の雑音（700）が threshold（500）を超えていても、15秒まで録り続けない
        d = SilenceDetector(0.1, threshold=500, silence_sec=0.5, max_sec=15, wait_sec=5)
        for _ in range(5):
            d.feed(4000)  # 話す
        n = 0
        while not d.feed(700):
            n += 1
            self.assertLess(n, 30)
        self.assertLess(d.elapsed, 2.0)

    def test_quiet_room_is_unchanged(self):
        d = SilenceDetector(0.1, threshold=500, silence_sec=0.3, max_sec=5, wait_sec=1)
        for lv in [50, 60, 1000, 900, 1200, 800]:
            self.assertFalse(d.feed(lv))
        self.assertTrue(d.spoke)
        self.assertEqual(d.level_bar(), 500)


class CodexCheatsheetTest(unittest.TestCase):
    def _prompt(self, files):
        import tempfile

        from ray import config

        got = {}

        class Proc:
            returncode = 0

            def communicate(self, prompt):
                got["prompt"] = prompt
                return "答えです。", ""

            def kill(self):
                pass

        with tempfile.TemporaryDirectory() as d:
            c = config.load("/nonexistent.toml")
            c["cmd_dir"] = d
            c["codex"]["enabled"] = True
            b = codex.CodexBrain(c, popen=lambda *a, **k: Proc(), run=lambda *a, **k: None, pull=lambda *_: None)
            b.ask("今日の筋トレのログは?", lambda t: None, where="cmd", files=files)
            sheet = codex.cheatsheet.text(c).strip()
        return got["prompt"], sheet

    def test_cheatsheet_only_when_codex_has_to_look_around(self):
        with_files, sheet = self._prompt({"Data/workout.md": "スクワット 3セット"})
        without, _ = self._prompt({})
        if not sheet:
            self.skipTest("早見表がない")
        head = sheet.splitlines()[0]  # 早見表の見出し（Cmd の場所は回ごとに違うので、見出しで見る）
        self.assertNotIn(head, with_files)  # Ray が先に読んで渡した：探さないので要らない
        self.assertIn(head, without)


class BackgroundSearchTest(Base):
    def test_voice_search_answers_now_and_reports_later(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["横浜駅の吉村家があります。"]])
        h, claude = self.hybrid(net)
        h.bg_brains = lambda: (h.search, h.gemini, None)
        h.cfg["search"]["wait_sec"] = 0.05  # 遅い調べもの：待つ時間より長くかかる
        fast = h.search.ask
        h.search.ask = lambda *a: (time.sleep(0.3), fast(*a))[1]
        got, done = [], threading.Event()
        h.on_report = lambda *a: (got.append(a), done.set())
        said = []
        res = h.ask("近くの家系ラーメン教えて", said.append)
        self.assertEqual(res.by, "search_later")
        self.assertEqual(said, [local.SEARCH_LATER])
        self.assertTrue(done.wait(5))
        q, report, answer, by = got[0]
        self.assertEqual(q, "近くの家系ラーメン教えて")
        self.assertIn("吉村家", answer)
        self.assertEqual(by, "gemini")
        self.assertIn("@画面 sources", report)  # 調べたページの一覧も、知らせるときに画面へ
        self.assertEqual(h.history[-1][2], "gemini")  # 「詳しく」の続きに使える
        self.assertFalse(claude.calls if hasattr(claude, "calls") else [])

    def test_quick_search_is_answered_on_the_spot(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["横浜駅の吉村家があります。"]])
        h, _ = self.hybrid(net)
        h.bg_brains = lambda: (h.search, h.gemini, None)
        h.on_report = lambda *a: self.fail("待つうちに終わったら、知らせに回さない")
        said = []
        res = h.ask("近くの家系ラーメン教えて", said.append)
        self.assertEqual(res.by, "gemini")
        self.assertNotIn(local.SEARCH_LATER, said)
        self.assertIn("吉村家", res.answer)
        self.assertTrue(any("@画面 sources" in x for x in said))

    def test_snow_is_weather(self):
        self.assertTrue(local.is_weather("今横浜は雪降ってる?"))
        self.assertTrue(local.is_weather("明日雨降るかな"))
        self.assertFalse(local.is_weather("雪見だいふく好き"))

    def test_chat_searches_right_away(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["横浜駅の吉村家があります。"]])
        h, _ = self.hybrid(net)
        h.on_report = lambda *a: self.fail("チャットは裏に回さない")
        local.STYLE.chat = True
        try:
            res = h.ask("近くの家系ラーメン教えて", lambda t: None)
        finally:
            local.STYLE.chat = False
        self.assertEqual(res.by, "gemini")

    def test_switch_off(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["横浜駅の吉村家があります。"]])
        h, _ = self.hybrid(net)
        h.cfg["search"]["background"] = False
        h.on_report = lambda *a: self.fail("切ってあるときは裏に回さない")
        self.assertEqual(h.ask("近くの家系ラーメン教えて", lambda t: None).by, "gemini")

    def test_assistant_announces_report_and_pushes(self):
        net = FakeNet()
        h, _ = self.hybrid(net)
        a = Assistant(self.cfg, h, FakeSpeaker(), StateHub(), log=lambda *x, **k: None)
        self.assertEqual(h.on_report, a.report)
        notes, pushes = [], []
        a.notify = lambda text, title="", source="ray", cue="ask": notes.append((text, title, source))

        class Push:
            def notify_later(self, *args, **kw):
                pushes.append((args, kw))
        a.push = Push()
        a.report("近くの家系ラーメン教えて", "@画面 sources {\"items\": []}\n横浜駅の吉村家があります。", "横浜駅の吉村家があります。", "gemini")
        text, title, source = notes[0]
        self.assertTrue(text.startswith("近くの家系ラーメンについて、見つけました。"))
        self.assertIn("@画面 sources", text)
        self.assertEqual(source, "ray")
        self.assertEqual(pushes[0][0][0], "調べがつきました")
        a.report("何か", "", "", "")
        self.assertIn("調べきれませんでした", notes[1][0])


if __name__ == "__main__":
    unittest.main()


class AffordTest(unittest.TestCase):
    """2026-12-21：「グランドセフトオート6を買う予算はある」が検索だけで答え、Cmd の家計を見なかった"""

    def test_afford_is_owner_money(self):
        from ray import route
        q = "グランドセフトオート6を買う予算はある"
        self.assertTrue(route.maybe_owner(q, "/tmp"))
        self.assertTrue(route.MONEY_ASK_RE.search(q))
        self.assertEqual(route.AFFORD_RE.search(q).group("item"), "グランドセフトオート6")
        self.assertEqual(route.AFFORD_RE.search("Switch2って買ってもいいかな").group("item"), "Switch2")

    def test_only_item_name_goes_to_search(self):
        from tests.test_search import FakeClaude
        from ray import config
        c = config.load("/nonexistent.toml")
        c["cmd_dir"] = "/tmp"
        h = local.HybridBrain(c, FakeClaude())
        asked = []

        class Found:
            answer = "通常版は9,800円です。"

        h.search.available = lambda: True
        h.search.ask = lambda text, history, on_text: (asked.append((text, history)), Found())[1]
        self.assertEqual(h._item_price("グランドセフトオート6を買う予算はある"), "通常版は9,800円です。")
        self.assertEqual(asked, [("グランドセフトオート6の値段", [])])
        self.assertEqual(h._item_price("今月の家計どう？"), "")


class NoTrainingCmdTest(unittest.TestCase):
    def test_household_items_stay_inside(self):
        from ray import route
        for q in ["今月の食費は？", "先月の光熱費いくら", "家賃の引き落としいつ"]:
            self.assertTrue(route.maybe_owner(q, "/tmp"), q)
            self.assertFalse(route.needs_search(q) and not route.maybe_owner(q, "/tmp"), q)

    def test_stream_number_chunks(self):
        # Cloudflare が数だけの切れはしを数として返しても止まらない
        import json
        from ray.freetier import FreeTierBrain
        from tests.test_freetier import FakeHttp, free
        http = FakeHttp({"groq": [["貯金は", 190000, "円です。"]]})
        f = free(http)
        self.assertEqual(f.ask([], "やあ", lambda t: None), "貯金は190000円です。")


class PhotoToCodexTest(unittest.TestCase):
    """写真つきの頼みは、まず Codex（Cmd・読むだけ）に写真を付けて渡す。だめなら Claude（2026-12-22）"""

    def setUp(self):
        import tempfile
        from pathlib import Path
        self.tmp = tempfile.TemporaryDirectory()
        self.up = Path(self.tmp.name)
        self.img = self.up / "a.jpg"
        self.img.write_bytes(b"\xff\xd8\xff")
        from ray import local
        self._orig = local.UPLOADS
        local.UPLOADS = self.up
        self.ask = f"添付画像を確認して、質問に答えてください。画像の場所：{self.img}。質問：これ買うべき？"

    def tearDown(self):
        from ray import local
        local.UPLOADS = self._orig
        self.tmp.cleanup()

    def test_parse(self):
        from ray import local
        self.assertEqual(local.photo_ask(self.ask, self.up), ([str(self.img.resolve())], "これ買うべき？"))
        out = f"添付画像を確認して、質問に答えてください。画像の場所：/etc/hosts。質問：何？"
        self.assertIsNone(local.photo_ask(out, self.up))  # 届いた写真のフォルダの外は渡さない
        self.assertIsNone(local.photo_ask("添付画像：これは何？", self.up))

    def test_goes_to_codex_with_image(self):
        from tests.test_codex import make
        h, claude, cx, _ = make(cmd=True)
        res = h.ask(self.ask, lambda t: None)
        self.assertEqual(res.by, "codex_cmd")
        self.assertEqual(cx.calls[0]["images"], [str(self.img.resolve())])
        self.assertEqual(cx.calls[0]["where"], "cmd")
        self.assertIsNotNone(cx.calls[0]["files"])  # 読むだけ（read-only）で動かす
        self.assertIn("これ買うべき？", cx.calls[0]["text"])
        self.assertNotIn(str(self.img), cx.calls[0]["text"])
        self.assertEqual(claude.calls, [])

    def test_codex_fails_then_claude(self):
        from tests.test_codex import FakeCodex, make
        h, claude, cx, _ = make(cmd=True, cx=FakeCodex(fail=True))
        self.assertEqual(h.ask(self.ask, lambda t: None).by, "claude")
        self.assertEqual(len(cx.calls), 1)  # Codex は1回だけ

    def test_switch_off(self):
        from tests.test_codex import make
        h, claude, cx, _ = make(cmd=True)
        h.cfg.setdefault("codex", {})["photo"] = False
        self.assertEqual(h.ask(self.ask, lambda t: None).by, "claude")
        self.assertEqual(cx.calls, [])

    def test_image_flag_comes_before_other_flags(self):
        from ray import codex
        from tests.test_local import cfg
        c = cfg()
        c.setdefault("codex", {}).setdefault("bin", "codex")
        cmd = codex.build_command(c, "self", read_only=True, images=["/x/a.jpg"])
        self.assertEqual(cmd[1:4], ["exec", "-i", "/x/a.jpg"])
        self.assertEqual(cmd[-1], "-")


class PhotoBuyRefsTest(PhotoToCodexTest):
    def test_buy_question_passes_diet_and_savings(self):
        from ray import local
        from tests.test_codex import make
        h, claude, cx, _ = make(cmd=True)
        seen = []
        import ray.codex as rc
        orig = rc.read_refs
        rc.read_refs = lambda root, refs: seen.extend(refs) or {}
        try:
            h.ask(self.ask, lambda t: None)
        finally:
            rc.read_refs = orig
        self.assertEqual(tuple(seen[:3]), local.PHOTO_BUY_REFS)
        self.assertIn("取り違えない", cx.calls[0]["text"])


class SplitJsonTest(unittest.TestCase):
    """画面の JSON を何行にも分けて書いても、声に混ぜない（2026-12-22：Gemini の答えで「title、…items。{」と読んだ）"""
    TEXT = '@画面 table {\n"title": "ジム",\n"items": [\n{"name": "A"}\n]\n}\n\n横浜付近を調べました。安い順です。'

    def test_stream(self):
        got = []
        s = local._Sentences(got.append)
        for i in range(0, len(self.TEXT), 7):
            s.feed(self.TEXT[i:i + 7])
        s.finish()
        self.assertTrue(got[0].startswith('@画面 table { "title": "ジム"'))
        self.assertEqual(s.answer, "横浜付近を調べました。 安い順です。")

    def test_parse(self):
        from ray import scenes
        sc = scenes.parse(self.TEXT)
        self.assertEqual(sc[0].kind, "table")
        self.assertEqual(sc[0].params["title"], "ジム")
        self.assertNotIn("title", scenes.strip_directives(self.TEXT))


class UrlAndResearchTest(Base):
    def setUp(self):
        super().setUp()
        from ray import reel
        orig = reel.transcript
        reel.transcript = lambda cfg, url, **k: {"text": "クリスバムステッドだと思って筋トレをしろ", "uploader": "shogunmind.7",
                                                 "title": "", "description": "主人公を演じろ。", "duration": 30} if url else None
        self.addCleanup(setattr, reel, "transcript", orig)

    def test_url_goes_to_claude_with_reading_note(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["分かりませんでした。"]])
        h, claude = self.hybrid(net)
        res = h.ask("https://www.instagram.com/reel/DgUlilsSXit/?fqnt=NzhlbnNpc2d3aXhq", lambda t: None)
        self.assertEqual(res.by, "claude")
        self.assertIn("ページを WebFetch", claude.calls[0]["text"])
        self.assertIn("クリスバムステッド", claude.calls[0]["text"])  # 音声を文字にしたものも Claude に渡る
        self.assertFalse(net.tavily_calls if hasattr(net, "tavily_calls") else [])

    def test_research_skips_search_api_on_the_spot(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["公営ジムが安いです。"]])
        h, claude = self.hybrid(net)
        h.cfg["search"]["background"] = False
        res = h.ask("神奈川県横浜市付近ワンデイジムお得情報", lambda t: None)
        self.assertEqual(res.by, "claude")
        self.assertIn("公式のページで料金・条件・期限", claude.calls[0]["text"])

    def test_research_in_background_goes_to_claude(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["公営ジムが安いです。"]])
        h, _ = self.hybrid(net)
        from tests.test_local import FakeClaude
        slow = FakeClaude()
        orig = slow.ask
        slow.ask = lambda text, on_text, **k: (time.sleep(0.3), orig(text, on_text))[1]
        h.bg_brains = lambda: (h.search, h.gemini, slow)
        h.cfg["search"]["wait_sec"] = 0.05
        got, done = [], threading.Event()
        h.on_report = lambda *a: (got.append(a), done.set())
        res = h.ask("横浜のワンデイジムのお得情報", lambda t: None)
        self.assertEqual(res.by, "search_later")
        self.assertTrue(done.wait(5))
        self.assertEqual(got[0][3], "claude")
        self.assertIn("言い換えた検索", slow.calls[0]["text"])

    def test_switch_off(self):
        net = FakeNet(tavily=[RAMEN], gemini=[["公営ジムが安いです。"]])
        h, claude = self.hybrid(net)
        h.cfg["search"].update(background=False, research=False)
        self.assertNotEqual(h.ask("横浜のジムを比較して調べて", lambda t: None).by, "claude")


class LoginUrlBrowserTest(unittest.TestCase):
    def test_login_sites_use_browser(self):
        from ray import pcops
        c = {}
        self.assertEqual(pcops.wanted(c, "https://www.instagram.com/reel/DgUlilsSXit/?fqnt=x"), {"browser"})
        self.assertEqual(pcops.wanted(c, "これどう？ https://x.com/a/status/1"), {"browser"})
        self.assertEqual(pcops.wanted(c, "https://example.com/news/1"), set())

    def test_codex_gets_browser_and_reading_note(self):
        from ray import reel
        orig_t = reel.transcript
        reel.transcript = lambda cfg, url, **k: {"text": "キリアンマーフィーだと思って歩け", "uploader": "", "title": "",
                                                 "description": "", "duration": 30}
        self.addCleanup(setattr, reel, "transcript", orig_t)
        from tests.test_codex import make
        h, claude, cx, _ = make(cmd=True)
        orig = local.pcops.start_browser
        local.pcops.start_browser = lambda cfg: None
        seen = {}
        h._ask_codex = lambda text, on_text, hist, why, where="self", ops=None, **k: seen.update(text=text, ops=ops) or None
        try:
            h.ask("https://www.instagram.com/reel/DgUlilsSXit/", lambda t: None)
        finally:
            local.pcops.start_browser = orig
        self.assertEqual(seen.get("ops"), {"browser"})
        self.assertIn("ページを WebFetch かブラウザで開き", seen["text"])
        self.assertIn("キリアンマーフィー", seen["text"])



class ReelTranscriptTest(unittest.TestCase):
    def test_video_url(self):
        from ray import reel
        self.assertEqual(reel.video_url("https://www.instagram.com/reel/DgUlilsSXit/?fqnt=x"),
                         "https://www.instagram.com/reel/DgUlilsSXit")
        self.assertEqual(reel.video_url("https://www.instagram.com/shogunmind.7/"), "")

    def test_transcript_uses_audio_and_removes_it(self):
        from ray import reel
        made = []

        class FakeYdl:
            def __init__(self, opts):
                self.out = opts["outtmpl"].replace("%(ext)s", "m4a")

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def extract_info(self, url, download=True):
                open(self.out, "wb").write(b"x")
                made.append(self.out)
                return {"uploader": "shogunmind.7", "description": "主人公を演じろ。", "duration": 40}

        reel._cache.clear()
        t = reel.transcript({}, "https://www.instagram.com/reel/A1/", ydl=FakeYdl, transcribe=lambda p: "キムタクだと思って")
        self.assertEqual(t["text"], "キムタクだと思って")
        self.assertIn("投稿者：shogunmind.7", reel.note(t))
        import os
        self.assertFalse(os.path.exists(made[0]))  # 取り出した音声は消す
        self.assertIsNone(reel.transcript({"reel": {"enabled": False}}, "https://www.instagram.com/reel/B2/"))


class CallNameTest(unittest.TestCase):
    """答えの中で「持ち主」と言わず「オペレーター」と呼ぶ（2026-12-26）"""

    def test_filter(self):
        from ray import guard
        self.assertEqual(guard.call_name("持ち主の記録では、週3回です。"), "オペレーターの記録では、週3回です。")
        self.assertEqual(guard.call_name("持ち主さん、どうぞ。"), "オペレーター、どうぞ。")
        self.assertEqual(guard.call_name("こんにちは。"), "こんにちは。")

    def test_rules_in_prompts(self):
        from ray import brain, codex, live
        for p in (live.LIVE_PROMPT, local.SPEAK_RULES, local.CHAT_RULES, brain.VOICE_PROMPT, codex.CODEX_CMD_PROMPT, codex.CODEX_CMD_ASK_PROMPT):
            self.assertIn("オペレーター", p)

    def test_assistant_speaks_the_name(self):
        from tests.test_ray import FakeSpeaker
        from tests.test_local import FakeClaude, cfg
        from ray import brain as rb

        class Owner(FakeClaude):
            def ask(self, text, on_text, session_id=None, confirmed=False):
                on_text("持ち主の記録では、週3回です。")
                return rb.Result(answer="持ち主の記録では、週3回です。", spoken=["持ち主の記録では、週3回です。"])
        sp = FakeSpeaker()
        a = Assistant(cfg(), Owner(), sp, StateHub(), log=lambda *x, **k: None)
        out = a.handle_text("この考え方をどう思う？")
        self.assertNotIn("持ち主", out)
        self.assertIn("オペレーター", out)
        self.assertTrue(any("オペレーター" in x for x in sp.said))
        self.assertFalse(any("持ち主" in x for x in sp.said))
